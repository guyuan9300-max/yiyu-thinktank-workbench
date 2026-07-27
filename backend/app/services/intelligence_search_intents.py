from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Iterable
from urllib.parse import urlparse

from app.db import Database, from_json, to_json
from app.services.intelligence_feedback import search_feedback_terms
from app.services.intelligence_timely_strategy import (
    TIMELY_STRATEGY_ROUTES,
    build_timely_research_strategy,
    strategy_source_inputs,
)
from app.services.public_search import search_public_web
from app.services.sandbox_registry import get_active_sandbox_setting


logger = logging.getLogger(__name__)

GENERATOR_VERSION = "p8-profile-gap-map-v1"
CONTENT_KINDS = ("profile_completion", "timely_intelligence")
PROFILE_TTL_HOURS = 72
TIMELY_TTL_HOURS = 24
PROFILE_INTENT_LIMIT = 56
TIMELY_INTENT_LIMIT = 64
QUERY_MAX_LEN = 88
DEFAULT_EXCLUDE_TERMS = [
    "小红书",
    "微信公众号",
    "登录后可见",
    "无来源截图",
]

PROFILE_SEARCH_DIMENSIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("官网与栏目", ("官网", "官方网站", "栏目", "关于我们")),
    ("机构简介", ("机构简介", "关于我们", "机构介绍")),
    ("登记信息", ("登记信息", "统一社会信用代码", "社会组织")),
    ("年报/信息公开", ("年报", "信息公开", "年度报告")),
    ("项目介绍", ("项目介绍", "项目", "服务内容")),
    ("服务对象/地域", ("服务对象", "服务范围", "区域")),
    ("项目成效", ("项目成效", "案例", "数据")),
    ("合作方", ("合作方", "伙伴", "资助方")),
    ("执行方法", ("执行方法", "课程", "培训")),
    ("负责人/团队", ("负责人", "团队", "采访")),
)
TIMELY_SEARCH_ROUTES: tuple[tuple[str, tuple[str, ...]], ...] = TIMELY_STRATEGY_ROUTES
FOCUS_STOPWORDS = {
    "官网",
    "官方网站",
    "介绍",
    "相关",
    "有关",
    "资料",
    "案例",
    "数据",
    "报道",
    "动态",
    "方向",
    "影响",
    "规则",
    "建设",
    "能力",
    "平台",
    "组织",
    "公益",
    "基金会",
    "智库",
    "项目",
    "服务",
    "政策",
}
BROAD_QUERY_TERMS = {
    "全国",
    "广东",
    "广州",
    "深圳",
    "佛山",
    "东莞",
    "珠海",
    "北京",
    "上海",
    "江苏",
    "浙江",
    "山东",
    "四川",
    "湖南",
    "湖北",
    "福建",
    "广西",
}
TIMELY_QUERY_NOISE_TERMS = (
    "官网",
    "官方网站",
    "首页",
    "简介",
    "介绍",
    "资料",
    "资料卡",
    "可补充",
    "已核验",
    "呈现",
    "说明从",
    "它在",
)
TIMELY_ROUTE_QUERY_TERMS = {
    "政策监管": ("政策", "通知"),
    "资助申报": ("公益创投", "资助", "申报"),
    "采购招标": ("政府购买服务", "采购", "招标"),
    "合作方动态": ("合作", "资助方"),
    "同类机构动态": ("案例", "启动"),
    "行业风险": ("监管", "合规"),
    "项目/方法趋势": ("案例", "培训"),
    "新闻舆情": ("报道", "案例"),
}

# M7: 公益+政府专业垂直域名. 给 brand_strategy 锐词 (心智素养/县教育局/学术合作 等)
# 加 site:domain 限定符 query, 把 360/搜狗/Bing 的搜索范围限定到这些专业站点,
# 大幅提升抓回资讯的"机会信号"密度 — 比普通公网搜索得到的"豆瓣阅读/百度知道"泛页面锐很多.
# 选源原则: 只选公开可索引的 (有 robots.txt + 公开页面), 不用反爬严的.
TIMELY_VERTICAL_SOURCE_DOMAINS: tuple[str, ...] = (
    "ccgp.gov.cn",         # 中国政府采购网 — 采购公告 (县教育局/民政局采购入口)
    "moe.gov.cn",          # 教育部 — 教育政策/中小学心理健康通知
    "mca.gov.cn",          # 民政部 — 社会组织/公益创投相关政策
    "nhc.gov.cn",          # 国家卫健委 — 儿童青少年心理健康政策
    "gongyishibao.com",    # 公益时报 — 公益行业新闻
    "shanda.cn",           # 善达网 — 公益垂直媒体
    "cfngo.org",           # 中基协官网 — 基金会专业内容
    "cdb.org.cn",          # 中国发展简报 — 公益深度报道
)


def _refresh_cycle_hours(db: Database, content_kind: str) -> int:
    key = (
        "intelligence_profile_completion_cycle_hours"
        if content_kind == "profile_completion"
        else "intelligence_timely_intelligence_cycle_hours"
    )
    default = PROFILE_TTL_HOURS if content_kind == "profile_completion" else TIMELY_TTL_HOURS
    try:
        value = int(get_active_sandbox_setting(db, key, str(default)))
    except Exception:
        value = default
    return max(1, min(value, 8760))


@dataclass(frozen=True)
class IntelligenceSearchScope:
    scope_type: str
    scope_id: str
    client_id: str
    project_module_id: str | None = None
    display_name: str = ""


@dataclass
class GeneratedSearchIntent:
    id: str
    scope_type: str
    scope_id: str
    client_id: str
    project_module_id: str | None
    content_kind: str
    query: str
    exclude_terms: list[str]
    source_inputs: list[str]
    reason: str
    priority: int
    status: str
    input_hash: str
    expires_at: str
    generator_version: str = GENERATOR_VERSION


@dataclass
class SearchIntentGenerationResult:
    scope: IntelligenceSearchScope
    intents: list[GeneratedSearchIntent] = field(default_factory=list)
    status: str = "ready"
    input_hash: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class SearchDiagnosticResult:
    intent_id: str | None
    query: str
    content_kind: str
    status: str
    provider: str
    raw_count: int = 0
    deduped_count: int = 0
    sample_hits: list[dict[str, str]] = field(default_factory=list)
    failure_reason: str = ""
    duration_ms: int = 0


@dataclass
class EnrichmentSeedSelection:
    seed_queries: list[str]
    gaps: list[str]


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _clean_text(value: object, *, max_len: int = 220) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:max_len]


def _safe_json(value: str | None, default: object) -> object:
    try:
        return from_json(value, default)
    except Exception:
        return default


def _as_text_list(value: object, *, limit: int = 12) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_items: Iterable[object] = re.split(r"[\n,，;；、]+", value)
    elif isinstance(value, list):
        raw_items = value
    elif isinstance(value, tuple):
        raw_items = value
    elif isinstance(value, dict):
        raw_items = value.values()
    else:
        raw_items = [value]
    items: list[str] = []
    for item in raw_items:
        if isinstance(item, dict):
            text = " ".join(_clean_text(part, max_len=60) for part in item.values() if _clean_text(part, max_len=60))
        else:
            text = _clean_text(item, max_len=120)
        if text and text not in items:
            items.append(text)
        if len(items) >= limit:
            break
    return items


def _dedupe(items: Iterable[str], *, limit: int = 20) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = _clean_text(item, max_len=140)
        if not text:
            continue
        key = re.sub(r"\s+", "", text).lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= limit:
            break
    return result


def _is_timely_query_noise(term: str) -> bool:
    text = _clean_text(term, max_len=120)
    if not text:
        return True
    if _normalize_domain(text):
        return True
    if any(token in text for token in TIMELY_QUERY_NOISE_TERMS):
        return True
    return False


def _clean_timely_query_atom(term: str) -> str:
    text = _clean_text(term, max_len=80)
    text = re.sub(r"^(与|和|及|以及)", "", text)
    text = re.sub(r"(等有关的?|相关的?|有关的?)", "", text)
    text = _clean_text(text, max_len=60)
    if _is_timely_query_noise(text):
        return ""
    if _is_too_generic_timely_atom(text):
        return ""
    return text


# M6: 太泛的 atom — 当它作为 atom 跟 route_terms 组合, 抓回来的全是无关泛资讯
# 例: "广东" × "通知" / "项目" × "北京" / "项目" × "公益创投"
# 这些 atom 应该被 BS atom (县教育局/学术合作方/心智素养) 替换掉, 不能占住 atom 池
_TIMELY_ATOM_BLOCKLIST: frozenset[str] = frozenset({
    # 省/直辖市 - 单独作为 atom 太泛
    "北京", "上海", "天津", "重庆",
    "广东", "广州", "深圳", "佛山", "东莞", "珠海", "中山", "湛江",
    "浙江", "杭州", "宁波",
    "江苏", "南京", "苏州",
    "山东", "济南", "青岛",
    "四川", "成都", "湖南", "湖北", "武汉", "福建", "厦门", "广西",
    "河南", "河北", "辽宁", "安徽", "云南", "贵州", "陕西", "西安",
    "新疆", "西藏", "内蒙古", "宁夏", "甘肃", "海南", "吉林", "黑龙江", "山西",
    # 单字通用名词 — 几乎不带语义
    "项目", "工作",
})


def _is_too_generic_timely_atom(atom: str) -> bool:
    """识别太泛的 atom (纯行政区/通用名词). 这些 atom 跟 route_terms 组合产生的 query
    召回率高但跟客户战略无关, 大量浪费搜索 quota.

    被 block 的 atom 应当让位给 brand_strategy 注入的应然相关方 (县教育局/学术合作方等)
    或者 timely_focus_atoms (用户在 focus 里写的真关注点)."""
    return atom in _TIMELY_ATOM_BLOCKLIST


def _timely_route_terms(route_label: str, fallback_terms: tuple[str, ...]) -> tuple[str, ...]:
    return TIMELY_ROUTE_QUERY_TERMS.get(route_label, fallback_terms[:2])


def _profile_tag_terms(strategy: dict[str, object], *, limit: int = 32) -> list[str]:
    tags = strategy.get("profileTags")
    weights = strategy.get("tagWeights")
    identity_terms = set(_as_text_list(strategy.get("identityTerms"), limit=12))
    weighted: list[tuple[str, int]] = []
    if isinstance(weights, dict):
        for term, weight in weights.items():
            text = _clean_text(term, max_len=80)
            if not text or text in identity_terms:
                continue
            try:
                score = int(weight or 0)
            except Exception:
                score = 0
            weighted.append((text, score))
    if not weighted and isinstance(tags, dict):
        source_order = ("focus", "serviceTargets", "projects", "methods", "resourceNeeds", "constraints", "regions", "domain")
        for index, key in enumerate(source_order):
            for term in _as_text_list(tags.get(key), limit=12):
                weighted.append((term, 90 - index * 5))
    weighted.sort(key=lambda item: (-item[1], len(item[0]), item[0]))
    return _dedupe((term for term, _weight in weighted), limit=limit)


def _extract_terms(*values: object, limit: int = 8) -> list[str]:
    chunks: list[str] = []
    for value in values:
        chunks.extend(_as_text_list(value, limit=24))
    terms: list[str] = []
    for chunk in chunks:
        for token in re.split(r"[\s,，;；、/|]+", chunk):
            cleaned = _clean_text(token, max_len=24)
            if len(cleaned) < 2:
                continue
            if cleaned in {"项目", "客户", "公益", "服务", "推进中", "内部陪伴"}:
                continue
            if cleaned not in terms:
                terms.append(cleaned)
            if len(terms) >= limit:
                return terms
    return terms


def _normalize_domain(value: str) -> str:
    text = _clean_text(value, max_len=180).strip("()（）[]【】<>《》。；;，,")
    if not text:
        return ""
    if not re.match(r"^https?://", text, re.I):
        text = f"https://{text}"
    try:
        parsed = urlparse(text)
    except Exception:
        return ""
    domain = (parsed.netloc or "").lower().removeprefix("www.")
    if "." not in domain:
        return ""
    return domain


def _extract_domains_from_text(value: object) -> list[str]:
    text = str(value or "")
    domains: list[str] = []
    for match in re.finditer(r"(?:https?://)?(?:www\.)?[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s，。；;、）)]*)?", text):
        domain = _normalize_domain(match.group(0))
        if domain and domain not in domains:
            domains.append(domain)
    return domains[:8]


def _strip_urls(value: str) -> str:
    return re.sub(r"(?:https?://)?(?:www\.)?[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s，。；;、）)]*)?", " ", value or "")


def _split_focus_atoms(lines: list[str], *, object_terms: list[str], limit: int = 16) -> list[str]:
    atoms: list[str] = []
    object_keys = {re.sub(r"\s+", "", item) for item in object_terms if item}
    for line in lines:
        text = _strip_urls(line)
        text = re.sub(r"[()（）【】《》“”\"']", " ", text)
        text = re.sub(r"(两大|相关|有关|方面|方向|影响|规则|平台|建设|能力|生存与发展)", " ", text)
        fragments = re.split(r"[\n。；;，,、/|和与及]+", text)
        for fragment in fragments:
            cleaned = _clean_text(fragment, max_len=40).strip(" 的地得等有关相关")
            if not cleaned or len(cleaned) < 2:
                continue
            if cleaned in FOCUS_STOPWORDS:
                continue
            if re.sub(r"\s+", "", cleaned) in object_keys:
                continue
            if cleaned not in atoms:
                atoms.append(cleaned)
            for token in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,16}", cleaned):
                token = token.strip()
                if token in FOCUS_STOPWORDS:
                    continue
                if re.sub(r"\s+", "", token) in object_keys:
                    continue
                if token not in atoms:
                    atoms.append(token)
                if len(atoms) >= limit:
                    return atoms
        if len(atoms) >= limit:
            break
    return atoms[:limit]


def _object_terms_from_context(context: dict[str, object], scope: IntelligenceSearchScope) -> list[str]:
    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    projects = [item for item in context.get("projects", []) or [] if isinstance(item, dict)]
    values: list[object] = [
        scope.display_name,
        client.get("name"),
        client.get("alias"),
        project.get("name") if project else "",
    ]
    values.extend(item.get("name") for item in projects[:4])
    return _dedupe(_extract_terms(*values, limit=16), limit=12)


def _official_domains_from_context(context: dict[str, object]) -> list[str]:
    values: list[object] = []
    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    values.extend([client.get("website"), client.get("url"), client.get("domain")])
    for directive in context.get("directives", []) or []:
        if not isinstance(directive, dict):
            continue
        values.extend(_directive_lines({"directives": [directive]}, "profile_completion_focus_json"))
        values.extend(_directive_lines({"directives": [directive]}, "timely_intelligence_focus_json"))
    domains: list[str] = []
    for value in values:
        for domain in _extract_domains_from_text(value):
            if domain not in domains:
                domains.append(domain)
    return domains[:4]


def _short_query(*parts: object, max_units: int = 5) -> str:
    units: list[str] = []
    site_unit = ""
    for part in parts:
        raw = _clean_text(part, max_len=80)
        if not raw:
            continue
        for token in re.split(r"[\s,，。;；、/|()（）]+", raw):
            token = _clean_text(token, max_len=36).strip("。；;，,")
            if not token:
                continue
            if token.startswith("site:"):
                site_unit = token
                continue
            if token in FOCUS_STOPWORDS and units:
                continue
            if token not in units:
                units.append(token)
            if len(units) >= max_units:
                break
        if len(units) >= max_units:
            break
    query_units = ([site_unit] if site_unit else []) + units[:max_units]
    return _clean_text(" ".join(query_units), max_len=QUERY_MAX_LEN)


def _recent_fetch_stats(context: dict[str, object], content_kind: str) -> dict[str, int]:
    stats = context.get("recentFetchStats") if isinstance(context.get("recentFetchStats"), dict) else {}
    value = stats.get(content_kind) if isinstance(stats.get(content_kind), dict) else {}
    return {
        "success": int(value.get("success") or 0),
        "no_results": int(value.get("no_results") or 0),
        "candidate_count": int(value.get("candidate_count") or 0),
    }


def _row_dict(row) -> dict[str, object]:
    return dict(row) if row is not None else {}


def _normalize_scope_type(scope_type: str) -> str:
    value = str(scope_type or "client").strip()
    return "project_module" if value in {"project", "project_module", "module"} else "client"


def resolve_intelligence_search_scope(db: Database, *, scope_type: str, scope_id: str) -> IntelligenceSearchScope:
    normalized_type = _normalize_scope_type(scope_type)
    normalized_id = str(scope_id or "").strip()
    if normalized_type == "project_module":
        project = db.fetchone("SELECT * FROM project_modules WHERE id = ?", (normalized_id,))
        if not project:
            raise ValueError("Project module not found")
        client_id = str(project["client_id"] or "")
        display_name = str(project["name"] or normalized_id)
        return IntelligenceSearchScope(
            scope_type="project_module",
            scope_id=normalized_id,
            client_id=client_id,
            project_module_id=normalized_id,
            display_name=display_name,
        )
    client = db.fetchone("SELECT * FROM clients WHERE id = ?", (normalized_id,))
    if not client:
        raise ValueError("Client not found")
    return IntelligenceSearchScope(
        scope_type="client",
        scope_id=normalized_id,
        client_id=normalized_id,
        project_module_id=None,
        display_name=str(client["name"] or normalized_id),
    )


def _collect_context(db: Database, scope: IntelligenceSearchScope) -> dict[str, object]:
    client = _row_dict(db.fetchone("SELECT * FROM clients WHERE id = ?", (scope.client_id,)))
    project = {}
    projects: list[dict[str, object]] = []
    flows: list[dict[str, object]] = []
    if scope.project_module_id:
        project = _row_dict(db.fetchone("SELECT * FROM project_modules WHERE id = ?", (scope.project_module_id,)))
        projects = [project] if project else []
        flow_rows = db.fetchall(
            "SELECT * FROM project_flows WHERE client_id = ? AND module_id = ? ORDER BY updated_at DESC LIMIT 8",
            (scope.client_id, scope.project_module_id),
        )
        flows = [_row_dict(row) for row in flow_rows]
    else:
        project_rows = db.fetchall(
            "SELECT * FROM project_modules WHERE client_id = ? ORDER BY updated_at DESC LIMIT 8",
            (scope.client_id,),
        )
        projects = [_row_dict(row) for row in project_rows]
        flow_rows = db.fetchall(
            "SELECT * FROM project_flows WHERE client_id = ? ORDER BY updated_at DESC LIMIT 12",
            (scope.client_id,),
        )
        flows = [_row_dict(row) for row in flow_rows]

    directive_keys: list[tuple[str, str]] = [("global", "")]
    directive_keys.append(("client", scope.client_id))
    if scope.project_module_id:
        directive_keys.append(("project_module", scope.project_module_id))
    clauses = " OR ".join(["(scope_type = ? AND scope_id = ?)"] * len(directive_keys))
    params: list[object] = []
    for key in directive_keys:
        params.extend(key)
    directive_rows = db.fetchall(
        f"SELECT * FROM intelligence_focus_directives WHERE {clauses} ORDER BY updated_at DESC",
        tuple(params),
    )
    directives = [_row_dict(row) for row in directive_rows]

    gap_rows = db.fetchall(
        """
        SELECT title, summary, content_markdown, confidence_score
        FROM organization_dna_v2_items
        WHERE module_kind = 'gap_dna'
          AND COALESCE(status, '') <> 'deprecated'
        ORDER BY updated_at DESC
        LIMIT 10
        """
    )
    gap_items = [_row_dict(row) for row in gap_rows]
    fetch_rows = db.fetchall(
        """
        SELECT content_kind, status, COUNT(1) AS count, SUM(candidate_count) AS candidate_count
        FROM intelligence_fetch_jobs
        WHERE scope_type = ? AND scope_id = ?
          AND content_kind IN ('profile_completion', 'timely_intelligence')
        GROUP BY content_kind, status
        """,
        (scope.scope_type, scope.scope_id),
    )
    recent_fetch_stats: dict[str, dict[str, int]] = {}
    for row in fetch_rows:
        kind = str(row["content_kind"] or "")
        status = str(row["status"] or "")
        bucket = recent_fetch_stats.setdefault(kind, {"success": 0, "no_results": 0, "failed": 0, "candidate_count": 0})
        bucket[status] = bucket.get(status, 0) + int(row["count"] or 0)
        bucket["candidate_count"] = bucket.get("candidate_count", 0) + int(row["candidate_count"] or 0)
    profile_rows = db.fetchall(
        """
        SELECT title, summary, key_points_json, tags_json
        FROM intelligence_items
        WHERE scope_type = ? AND scope_id = ?
          AND content_kind = 'profile_completion'
          AND user_status = 'active'
        ORDER BY created_at DESC
        LIMIT 80
        """,
        (scope.scope_type, scope.scope_id),
    )
    profile_items = [_row_dict(row) for row in profile_rows]

    context = {
        "client": client,
        "project": project,
        "projects": projects,
        "flows": flows,
        "directives": directives,
        "gapItems": gap_items,
        "profileItems": profile_items,
        "recentFetchStats": recent_fetch_stats,
        "feedbackTerms": {
            kind: search_feedback_terms(db, scope_type=scope.scope_type, scope_id=scope.scope_id, content_kind=kind)
            for kind in CONTENT_KINDS
        },
    }
    context["profileGapMap"] = _profile_gap_map_from_context(context)
    return context


def _context_hash(context: dict[str, object], content_kinds: list[str]) -> str:
    payload = {
        "version": GENERATOR_VERSION,
        "contentKinds": content_kinds,
        "client": context.get("client"),
        "project": context.get("project"),
        "projects": context.get("projects"),
        "flows": context.get("flows"),
        "directives": context.get("directives"),
        "gapItems": context.get("gapItems"),
        "profileItems": context.get("profileItems"),
        "profileGapMap": context.get("profileGapMap"),
        "timelyResearchStrategy": context.get("timelyResearchStrategy"),
        "recentFetchStats": context.get("recentFetchStats"),
        "feedbackTerms": context.get("feedbackTerms"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _directive_lines(context: dict[str, object], key: str) -> list[str]:
    lines: list[str] = []
    for directive in context.get("directives", []) or []:
        if not isinstance(directive, dict):
            continue
        lines.extend(_as_text_list(_safe_json(str(directive.get(key) or "[]"), []), limit=12))
    return _dedupe(lines, limit=16)


def _exclude_terms(context: dict[str, object]) -> list[str]:
    excludes = list(DEFAULT_EXCLUDE_TERMS)
    for directive in context.get("directives", []) or []:
        if isinstance(directive, dict):
            excludes.extend(_as_text_list(_safe_json(str(directive.get("exclude_json") or "[]"), []), limit=12))
    feedback_terms = context.get("feedbackTerms") if isinstance(context.get("feedbackTerms"), dict) else {}
    for value in feedback_terms.values():
        if isinstance(value, dict):
            excludes.extend(_as_text_list(value.get("negative"), limit=8))
    return _dedupe(excludes, limit=20)


def _profile_gap_phrases(context: dict[str, object]) -> list[str]:
    default_gaps = [
        "登记信息 信息公开",
        "年报 信息公开",
        "服务对象 规模",
        "项目成效 报告",
        "合作方 执行方法",
        "公开报告 filetype:pdf",
    ]
    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    projects = [item for item in context.get("projects", []) or [] if isinstance(item, dict)]
    if not str(client.get("intro") or "").strip():
        default_gaps.append("机构简介 官网")
    if projects:
        default_gaps.extend(["项目介绍", "项目时间线 案例"])
    focused_gaps = _directive_lines(context, "profile_completion_focus_json")
    feedback_terms = context.get("feedbackTerms") if isinstance(context.get("feedbackTerms"), dict) else {}
    profile_feedback = feedback_terms.get("profile_completion") if isinstance(feedback_terms.get("profile_completion"), dict) else {}
    focused_gaps.extend(_as_text_list(profile_feedback.get("positive"), limit=8))
    gaps = [*focused_gaps, *default_gaps]
    for item in context.get("gapItems", []) or []:
        if isinstance(item, dict):
            gaps.extend(_as_text_list([item.get("title"), item.get("summary")], limit=3))
    return _dedupe(gaps, limit=14)


def _profile_dimension_hits(*values: object) -> list[str]:
    corpus = " ".join(_as_text_list(values, limit=40))
    hits: list[str] = []
    for label, keywords in PROFILE_SEARCH_DIMENSIONS:
        if any(keyword and keyword in corpus for keyword in keywords):
            hits.append(label)
    return _dedupe(hits, limit=12)


def _profile_dimension_order(label: str) -> int:
    for index, (dimension, _keywords) in enumerate(PROFILE_SEARCH_DIMENSIONS):
        if dimension == label:
            return index
    return 999


def _profile_gap_map_from_context(context: dict[str, object]) -> dict[str, object]:
    entries: dict[str, dict[str, object]] = {
        label: {"status": "missing", "sourceCount": 0, "coveredTags": [], "missingTags": list(keywords[:3])}
        for label, keywords in PROFILE_SEARCH_DIMENSIONS
    }

    def mark(label: str, status: str, tag: str = "", source_count: int = 0) -> None:
        entry = entries.get(label)
        if not entry:
            return
        current = str(entry.get("status") or "missing")
        if current == "covered" and status != "covered":
            return
        if status == "covered" or current == "missing":
            entry["status"] = status
        entry["sourceCount"] = int(entry.get("sourceCount") or 0) + source_count
        if tag:
            entry["coveredTags"] = _dedupe([*_as_text_list(entry.get("coveredTags"), limit=8), tag], limit=8)

    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    projects = [item for item in context.get("projects", []) or [] if isinstance(item, dict)]
    client_text = " ".join(
        _as_text_list(
            [client.get("name"), client.get("alias"), client.get("domain"), client.get("type"), client.get("intro"), client.get("stage")],
            limit=12,
        )
    )
    for label in _profile_dimension_hits(client_text):
        mark(label, "partial", "基础字段")
    for project in projects:
        project_text = " ".join(
            _as_text_list(
                [
                    project.get("name"),
                    project.get("goal"),
                    project.get("description"),
                    _safe_json(str(project.get("keywords_json") or "[]"), []),
                ],
                limit=12,
            )
        )
        for label in _profile_dimension_hits(project_text):
            mark(label, "partial", "项目字段")
    for row in context.get("profileItems", []) or []:
        if not isinstance(row, dict):
            continue
        tags = _safe_json(str(row.get("tags_json") or "[]"), [])
        points = _safe_json(str(row.get("key_points_json") or "[]"), [])
        for label in _profile_dimension_hits(row.get("title"), row.get("summary"), tags, points):
            mark(label, "covered", "已成卡资料", 1)
    covered = sorted([label for label, entry in entries.items() if entry.get("status") == "covered"], key=_profile_dimension_order)
    partial = sorted([label for label, entry in entries.items() if entry.get("status") == "partial"], key=_profile_dimension_order)
    missing = sorted([label for label, entry in entries.items() if entry.get("status") != "covered"], key=_profile_dimension_order)
    return {"dimensions": entries, "covered": covered, "partial": partial, "missing": missing}


def _profile_gap_description(gap: str) -> str:
    normalized = _clean_text(gap, max_len=120)
    descriptions = [
        (("官网",), "优先查找官网首页、栏目导航、关于我们、项目、信息公开等可信入口，作为后续下钻和事实抽取的底座。"),
        (("登记", "信息公开"), "查找可确认主体身份、登记机关、统一社会信用代码、法定代表人、住所、业务范围等固定资料的可靠公开页面。"),
        (("年报", "信息公开"), "查找年度报告、信息公开页面或公开披露文件，用于补足组织年度运营、项目、财务或治理资料。"),
        (("服务对象",), "查找服务对象、服务范围、地域、受益群体和覆盖场景等可复用事实。"),
        (("服务对象", "规模"), "查找服务对象、覆盖区域、受益人数、服务规模等可复用事实，避免只采纳泛泛介绍。"),
        (("项目成效", "报告"), "查找项目成果、评估、案例或公开报告，用于补足项目成效和证据材料。"),
        (("合作方", "执行方法"), "查找合作机构、资助方、执行路径、服务方法等可复用事实。"),
        (("公开报告",), "查找 PDF、报告、白皮书、案例材料等正文可清洗的公开文件。"),
        (("机构简介", "官网"), "优先查找客户/项目官网或权威公开介绍，用于补足机构定位和公开服务描述。"),
        (("项目介绍",), "查找项目概况、目标、服务内容、执行周期、服务对象和成效资料。"),
    ]
    for keywords, description in descriptions:
        if all(keyword in normalized for keyword in keywords):
            return f"资料补全缺口：{normalized}。详细需求：{description}"
    return f"资料补全缺口：{normalized}。详细需求：查找能确认属于当前客户/项目、可补足资料缺口、并能提炼为可复用事实的中文公开资料。"


def _source_inputs(context: dict[str, object]) -> list[str]:
    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    inputs = [
        f"client:{client.get('name', '')}",
        f"client_domain:{client.get('domain', '')}",
        f"client_stage:{client.get('stage', '')}",
    ]
    if project:
        inputs.append(f"project:{project.get('name', '')}")
    inputs.extend(f"focus:{line}" for line in _directive_lines(context, "profile_completion_focus_json")[:4])
    inputs.extend(f"focus:{line}" for line in _directive_lines(context, "timely_intelligence_focus_json")[:4])
    feedback_terms = context.get("feedbackTerms") if isinstance(context.get("feedbackTerms"), dict) else {}
    for kind, value in feedback_terms.items():
        if isinstance(value, dict):
            inputs.extend(f"feedback:{kind}:positive:{line}" for line in _as_text_list(value.get("positive"), limit=3))
            inputs.extend(f"feedback:{kind}:negative:{line}" for line in _as_text_list(value.get("negative"), limit=3))
    return _dedupe(inputs, limit=16)


def _make_intent(
    *,
    scope: IntelligenceSearchScope,
    content_kind: str,
    query: str,
    reason: str,
    priority: int,
    exclude_terms: list[str],
    source_inputs: list[str],
    input_hash: str,
    expires_at: str,
) -> GeneratedSearchIntent:
    normalized_query = _short_query(query, max_units=6)
    return GeneratedSearchIntent(
        id=_new_id("isint"),
        scope_type=scope.scope_type,
        scope_id=scope.scope_id,
        client_id=scope.client_id,
        project_module_id=scope.project_module_id,
        content_kind=content_kind,
        query=normalized_query,
        exclude_terms=exclude_terms,
        source_inputs=source_inputs,
        reason=_clean_text(reason, max_len=240),
        priority=max(1, min(int(priority), 100)),
        status="ready",
        input_hash=input_hash,
        expires_at=expires_at,
    )


def _brand_strategy_atoms(brand_strategy: object | None) -> list[str]:
    """从 brand_strategy_extract 拿可作搜索 atom 的核心短语.

    主要来源 stakeholders[].name — 它们是 LLM 抽取时已经结构化的"应然相关方"
    名字, 比如"县教育局"/"学术合作方"/"99公益日单次捐赠公众",
    天然适合作为 timely_intelligence 路线 × atom 组合的左侧词,
    比规则引擎机械拼"项目 × 广东"靠战略真信号近得多.
    """
    if not isinstance(brand_strategy, dict):
        return []
    atoms: list[str] = []
    for item in brand_strategy.get("stakeholders") or []:
        if isinstance(item, dict):
            name = _clean_text(item.get("name") or "", max_len=20)
            if name:
                atoms.append(name)
    return _dedupe(atoms, limit=10)


def _build_rule_intents(
    *,
    scope: IntelligenceSearchScope,
    context: dict[str, object],
    content_kinds: list[str],
    input_hash: str,
    timestamp: str,
    cycle_hours: dict[str, int],
) -> list[GeneratedSearchIntent]:
    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    projects = [item for item in context.get("projects", []) or [] if isinstance(item, dict)]
    flows = [item for item in context.get("flows", []) or [] if isinstance(item, dict)]
    client_name = _clean_text(client.get("name") or scope.display_name)
    domain = _clean_text(client.get("domain") or "")
    stage = _clean_text(client.get("stage") or "")
    project_name = _clean_text(project.get("name") or "")
    project_terms = _extract_terms(
        project.get("name"),
        project.get("goal"),
        project.get("description"),
        _safe_json(str(project.get("keywords_json") or "[]"), []),
        *[_safe_json(str(item.get("keywords_json") or "[]"), []) for item in projects[:4]],
        *[item.get("risk_points_json") for item in flows[:3]],
        limit=8,
    )
    base_object = " ".join(_dedupe([client_name, project_name], limit=2)).strip()
    object_with_domain = " ".join(_dedupe([base_object, domain], limit=4)).strip()
    excludes = _exclude_terms(context)
    inputs = _source_inputs(context)
    base_inputs = [item for item in inputs if not item.startswith("focus:")]
    profile_focus_inputs = [
        f"focus:{line}" for line in _directive_lines(context, "profile_completion_focus_json")[:4]
    ]
    timely_focus_inputs = [
        f"focus:{line}" for line in _directive_lines(context, "timely_intelligence_focus_json")[:4]
    ]
    object_terms = _object_terms_from_context(context, scope)
    object_primary = client_name or scope.display_name or (object_terms[0] if object_terms else "")
    object_aliases = _dedupe([*object_terms, base_object, client_name], limit=4)
    official_domains = _official_domains_from_context(context)
    profile_focus_atoms = _split_focus_atoms(
        _directive_lines(context, "profile_completion_focus_json"),
        object_terms=object_terms,
        limit=16,
    )
    timely_focus_atoms = _split_focus_atoms(
        _directive_lines(context, "timely_intelligence_focus_json"),
        object_terms=object_terms,
        limit=16,
    )
    intents: list[GeneratedSearchIntent] = []
    if "profile_completion" in content_kinds:
        profile_expires = (datetime.fromisoformat(timestamp) + timedelta(hours=cycle_hours.get("profile_completion", PROFILE_TTL_HOURS))).isoformat()
        profile_stats = _recent_fetch_stats(context, "profile_completion")
        profile_gap_map = context.get("profileGapMap") if isinstance(context.get("profileGapMap"), dict) else _profile_gap_map_from_context(context)
        profile_dimension_status = {
            label: str(item.get("status") or "missing")
            for label, item in (profile_gap_map.get("dimensions") if isinstance(profile_gap_map.get("dimensions"), dict) else {}).items()
            if isinstance(item, dict)
        }
        profile_surface_inputs = [*base_inputs, *profile_focus_inputs, "search_surface:profile_matrix"]
        if profile_stats["no_results"] > max(6, profile_stats["success"] * 2):
            profile_surface_inputs.append("search_surface:relaxed_after_no_results")
        intent_index = 0
        status_rank = {"missing": 0, "partial": 1, "covered": 2}
        ordered_dimensions = sorted(
            PROFILE_SEARCH_DIMENSIONS,
            key=lambda item: (status_rank.get(profile_dimension_status.get(item[0], "missing"), 0), _profile_dimension_order(item[0])),
        )
        for dimension_index, (label, keywords) in enumerate(ordered_dimensions, start=1):
            dimension_status = profile_dimension_status.get(label, "missing")
            primary_keyword = keywords[0]
            variants = [
                (f"{label}：宽搜", _short_query(object_primary, primary_keyword, max_units=3)),
                (f"{label}：对象限定", _short_query(object_aliases[0] if object_aliases else object_primary, keywords[1] if len(keywords) > 1 else primary_keyword, max_units=3)),
            ]
            for official_domain in official_domains[:2]:
                variants.append((f"{label}：官网限定", _short_query(f"site:{official_domain}", object_primary, primary_keyword, max_units=3)))
            if profile_stats["no_results"] > max(6, profile_stats["success"] * 2):
                variants.append((f"{label}：空搜放宽", _short_query(object_primary, label, max_units=3)))
            if dimension_status == "covered":
                variants = variants[:1]
            for route_label, query in variants:
                if not query:
                    continue
                intent_index += 1
                intents.append(
                    _make_intent(
                        scope=scope,
                        content_kind="profile_completion",
                        query=query,
                        reason=f"资料补全缺口：{label}。状态：{dimension_status}。路线：{route_label}。{_profile_gap_description(label)}",
                        priority=(106 if dimension_status == "missing" else 94 if dimension_status == "partial" else 72) - dimension_index - min(intent_index // 6, 8),
                        exclude_terms=excludes,
                        source_inputs=[*profile_surface_inputs, f"profile_dimension:{label}", f"profile_gap_status:{dimension_status}"],
                        input_hash=input_hash,
                        expires_at=profile_expires,
                    )
                )
        for focus_index, atom in enumerate(profile_focus_atoms[:14], start=1):
            focus_queries = [
                ("重点关注：对象限定", _short_query(object_primary, atom, max_units=3)),
            ]
            for official_domain in official_domains[:2]:
                focus_queries.append(("重点关注：官网限定", _short_query(f"site:{official_domain}", atom, max_units=3)))
            for route_label, query in focus_queries:
                if not query:
                    continue
                intents.append(
                    _make_intent(
                        scope=scope,
                        content_kind="profile_completion",
                        query=query,
                        reason=f"用户重点关注：{atom}。路线：{route_label}，用于优先补充相关资料，但不覆盖基础缺口。",
                        priority=108 - min(focus_index, 18),
                        exclude_terms=excludes,
                        source_inputs=[*profile_surface_inputs, f"focus_atom:{atom}"],
                        input_hash=input_hash,
                        expires_at=profile_expires,
                    )
                )
        for item in context.get("gapItems", []) or []:
            if not isinstance(item, dict):
                continue
            for gap_atom in _split_focus_atoms(_as_text_list([item.get("title"), item.get("summary")], limit=3), object_terms=object_terms, limit=4):
                intents.append(
                    _make_intent(
                        scope=scope,
                        content_kind="profile_completion",
                        query=_short_query(object_primary, gap_atom, max_units=3),
                        reason=f"数据中心资料缺口：{gap_atom}。路线：缺口补充。",
                        priority=84,
                        exclude_terms=excludes,
                        source_inputs=[*profile_surface_inputs, "data_center_gap"],
                        input_hash=input_hash,
                        expires_at=profile_expires,
                    )
                )
        if project_terms:
            intents.append(
                _make_intent(
                    scope=scope,
                    content_kind="profile_completion",
                    query=_short_query(base_object or client_name, *project_terms[:3], "公开资料", max_units=5),
                    reason="由项目关键词生成的公开资料补全意图",
                    priority=86,
                    exclude_terms=excludes,
                    source_inputs=profile_surface_inputs,
                    input_hash=input_hash,
                    expires_at=profile_expires,
                )
            )
    if "timely_intelligence" in content_kinds:
        timely_expires = (datetime.fromisoformat(timestamp) + timedelta(hours=cycle_hours.get("timely_intelligence", TIMELY_TTL_HOURS))).isoformat()
        timely_stats = _recent_fetch_stats(context, "timely_intelligence")
        strategy = context.get("timelyResearchStrategy") if isinstance(context.get("timelyResearchStrategy"), dict) else {}
        strategy_routes = [item for item in strategy.get("routes", []) or [] if isinstance(item, dict)]
        strategy_atoms = _dedupe(
            [
                cleaned
                for cleaned in (
                    _clean_timely_query_atom(term)
                    for term in [*_profile_tag_terms(strategy, limit=30), *_as_text_list(strategy.get("searchAtoms"), limit=24)]
                )
                if cleaned
            ],
            limit=30,
        )
        strategy_regions = _dedupe(_as_text_list(strategy.get("regions"), limit=6), limit=6)
        timely_surface_inputs = [*base_inputs, *timely_focus_inputs, "search_surface:timely_strategy", *strategy_source_inputs(strategy)]
        if timely_stats["no_results"] > max(4, timely_stats["success"] * 2):
            timely_surface_inputs.append("search_surface:relaxed_after_no_results")
        timely_atoms = _dedupe(
            [
                cleaned
                for cleaned in (
                    _clean_timely_query_atom(term)
                    for term in [*strategy_atoms, *timely_focus_atoms[:10]]
                )
                if cleaned
            ],
            limit=30,
        ) or [domain or "公益"]
        # 注入 brand_strategy 应然相关方 → 让规则 query 含"县教育局"/"学术合作方"等战略锐词,
        # 直接替换掉原本规则引擎机械拼出的"项目 × 广东""项目 × 北京"这种泛词
        bs_atoms = _brand_strategy_atoms(context.get("brandStrategy"))
        if bs_atoms:
            timely_atoms = _dedupe([*bs_atoms, *timely_atoms], limit=30)
        feedback_terms = context.get("feedbackTerms") if isinstance(context.get("feedbackTerms"), dict) else {}
        timely_feedback = feedback_terms.get("timely_intelligence") if isinstance(feedback_terms.get("timely_intelligence"), dict) else {}
        for line in _as_text_list(timely_feedback.get("positive"), limit=6):
            timely_atoms.extend(_split_focus_atoms([line], object_terms=object_terms, limit=4))
        timely_atoms = _dedupe(timely_atoms, limit=30)
        route_index = 0
        route_specs: list[tuple[str, tuple[str, ...], list[str]]] = []
        if strategy_routes:
            for route in strategy_routes:
                label = _clean_text(route.get("label"), max_len=40)
                keywords = tuple(_as_text_list(route.get("keywords"), limit=6))
                atoms = _dedupe(
                    [
                        cleaned
                        for cleaned in (
                            _clean_timely_query_atom(term)
                            for term in _as_text_list(route.get("atoms"), limit=8)
                        )
                        if cleaned
                    ],
                    limit=8,
                )
                if label and keywords:
                    route_specs.append((label, keywords, atoms))
        if not route_specs:
            route_specs = [(label, terms, timely_atoms[:8]) for label, terms in TIMELY_SEARCH_ROUTES]

        # M5: 把 brand_strategy 应然相关方词作为最优先 route, 抢 route_index 1-N. 这样
        # BS 词的 query priority = 98-1, 98-2, ... 跟规则引擎泛词(广东/项目/北京)平起平坐
        # 甚至更高. 不这样做的话 strategy_routes 自身 atoms(含行政区)会抢前 priority 槽位,
        # BS 词被压到 P79-88, 搜索 quota 全被泛词吃掉.
        if bs_atoms:
            bs_route_spec = (
                "战略相关方机会",
                ("机会", "采购", "项目", "申报", "合作", "通知"),
                bs_atoms,
            )
            route_specs.insert(0, bs_route_spec)

        for route_label, route_terms, route_atoms in route_specs:
            atoms_for_route = _dedupe([*route_atoms, *timely_atoms], limit=10)
            route_query_terms = _timely_route_terms(route_label, route_terms)
            for atom in atoms_for_route:
                route_index += 1
                query_variants = [
                    (f"{route_label}：快侦察", _short_query(atom, *route_query_terms[:2], max_units=4)),
                ]
                if strategy_regions:
                    query_variants.append((f"{route_label}：地域主题", _short_query(strategy_regions[0], atom, route_query_terms[0], max_units=4)))
                if domain:
                    query_variants.append((f"{route_label}：领域主题", _short_query(domain, atom, route_query_terms[0], max_units=4)))
                if route_label in {"合作方动态", "新闻舆情"} and (object_with_domain or client_name):
                    query_variants.append((f"{route_label}：公开点名", _short_query(object_with_domain or client_name, route_query_terms[0], max_units=4)))
                for reason, query in query_variants:
                    if not query:
                        continue
                    route_source_inputs = [
                        *timely_surface_inputs,
                        f"timely_route:{route_label}",
                        f"strategy_atom:{atom}",
                        "tag_profile:v1",
                    ]
                    if "公开点名" in reason:
                        route_source_inputs.append("strategy_named_lookup")
                    intents.append(
                        _make_intent(
                            scope=scope,
                            content_kind="timely_intelligence",
                            query=query,
                            reason=f"用户关注/对象标签：{atom}。时效情报路线：{reason}。",
                            priority=98 - min(route_index, 28),
                            exclude_terms=excludes,
                            source_inputs=route_source_inputs,
                            input_hash=input_hash,
                            expires_at=timely_expires,
                        )
                    )
            # M7: 给"战略相关方机会"这个 route (route_specs[0], 含 bs_atoms) 额外加
            # site:专业域名 限定符变种 — 把 360/搜狗/Bing 的搜索范围限定到公益+政府
            # 专业站点 (中国政府采购网 / 教育部 / 民政部 / 公益时报 / 中基协 等).
            # 大幅提升机会信号密度: 比泛公网搜索拿到的"豆瓣阅读/百度知道/创业网"更锐.
            if route_label == "战略相关方机会":
                for atom in atoms_for_route[:6]:
                    for domain_idx, vertical_domain in enumerate(TIMELY_VERTICAL_SOURCE_DOMAINS):
                        vertical_query = _short_query(f"site:{vertical_domain}", atom, max_units=3)
                        if not vertical_query:
                            continue
                        intents.append(
                            _make_intent(
                                scope=scope,
                                content_kind="timely_intelligence",
                                query=vertical_query,
                                reason=f"专业垂直源限定：{vertical_domain} × {atom}",
                                # priority 92-85 — 比 BS 普通组合(P95-97)略低, 不抢 top
                                # 槽位但确保在前 30 名能被搜索, 抓回的资讯质量天然高.
                                priority=92 - domain_idx,
                                exclude_terms=excludes,
                                source_inputs=[
                                    *timely_surface_inputs,
                                    f"timely_route:{route_label}",
                                    f"strategy_atom:{atom}",
                                    f"vertical_source:{vertical_domain}",
                                    "tag_profile:v1",
                                ],
                                input_hash=input_hash,
                                expires_at=timely_expires,
                            )
                        )
        for route_index, (route_label, route_terms) in enumerate(TIMELY_SEARCH_ROUTES, start=1):
            baseline_atom = timely_atoms[(route_index - 1) % len(timely_atoms)] if timely_atoms else "公益"
            route_query_terms = _timely_route_terms(route_label, route_terms)
            intents.append(
                _make_intent(
                    scope=scope,
                    content_kind="timely_intelligence",
                    query=_short_query(baseline_atom, *route_query_terms[:2], max_units=4),
                    reason=f"时效情报标签基础路线：{route_label}。",
                    priority=86 - route_index,
                    exclude_terms=excludes,
                    source_inputs=[*timely_surface_inputs, f"timely_route:{route_label}", "strategy_baseline", "tag_profile:v1"],
                    input_hash=input_hash,
                    expires_at=timely_expires,
                )
            )
        if project_terms:
            intents.append(
                _make_intent(
                    scope=scope,
                    content_kind="timely_intelligence",
                    query=_short_query(*project_terms[:3], "机会", max_units=4),
                    reason="由项目/方法标签生成的时效机会搜索意图，不默认要求点名当前对象",
                    priority=84,
                    exclude_terms=excludes,
                    source_inputs=[*timely_surface_inputs, "tag_profile:v1"],
                    input_hash=input_hash,
                    expires_at=timely_expires,
                )
            )
    return intents


def _build_ai_prompt(context: dict[str, object], content_kind: str) -> tuple[str, str]:
    client = context.get("client") if isinstance(context.get("client"), dict) else {}
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    projects = [item for item in context.get("projects", []) or [] if isinstance(item, dict)]
    flows = [item for item in context.get("flows", []) or [] if isinstance(item, dict)]
    object_name = _clean_text(project.get("name") or client.get("name") or "工作对象")
    prompt_lines = [
        f"客户：{_clean_text(client.get('name'))}",
        f"领域：{_clean_text(client.get('domain'))}",
        f"阶段：{_clean_text(client.get('stage'))}",
        f"简介：{_clean_text(client.get('intro'), max_len=160)}",
    ]
    if project:
        prompt_lines.append(f"项目：{_clean_text(project.get('name'))}")
        prompt_lines.append(f"项目目标：{_clean_text(project.get('goal'), max_len=160)}")
        prompt_lines.append(f"项目描述：{_clean_text(project.get('description'), max_len=160)}")
        prompt_lines.append(f"项目关键词：{'、'.join(_as_text_list(_safe_json(str(project.get('keywords_json') or '[]'), []), limit=8))}")
    elif projects:
        prompt_lines.append("相关项目：" + "、".join(_clean_text(item.get("name"), max_len=40) for item in projects[:5]))
    if flows:
        prompt_lines.append("流程风险：" + "、".join(_clean_text(item.get("risk_points_json"), max_len=80) for item in flows[:3] if item.get("risk_points_json")))
    focus_key = "profile_completion_focus_json" if content_kind == "profile_completion" else "timely_intelligence_focus_json"
    focus_lines = _directive_lines(context, focus_key)
    if focus_lines:
        prompt_lines.append("用户关注：" + "、".join(focus_lines[:6]))
    feedback_terms = context.get("feedbackTerms") if isinstance(context.get("feedbackTerms"), dict) else {}
    feedback = feedback_terms.get(content_kind) if isinstance(feedback_terms.get(content_kind), dict) else {}
    positive_feedback = _as_text_list(feedback.get("positive"), limit=6)
    negative_feedback = _as_text_list(feedback.get("negative"), limit=6)
    if positive_feedback:
        prompt_lines.append("对象内正反馈主题：" + "、".join(positive_feedback))
    if negative_feedback:
        prompt_lines.append("对象内负反馈/少看：" + "、".join(negative_feedback))
    gap_lines = []
    for item in context.get("gapItems", []) or []:
        if isinstance(item, dict):
            gap_lines.extend(_as_text_list([item.get("title"), item.get("summary")], limit=2))
    if gap_lines:
        prompt_lines.append("组织缺口：" + "、".join(_dedupe(gap_lines, limit=6)))

    # 用户上传的战略文档抽取结果 (brand_strategy_extractor 输出). 没数据时跳过.
    # 这块比 client.intro/domain 等浅信息更锐, 给 LLM 一个"客户真实想做的事"的钉子,
    # 避免它只从机构名+赛道泛泛展开, 抓出来的查询词会更贴战略而不是同赛道泛词.
    brand_strategy = context.get("brandStrategy") if isinstance(context.get("brandStrategy"), dict) else None
    if brand_strategy:
        so = _clean_text(brand_strategy.get("strategicObjective"), max_len=240)
        methodology_txt = _clean_text(brand_strategy.get("methodology"), max_len=240)
        if so:
            prompt_lines.append(f"客户战略主张（用户已确认）：{so}")
        if methodology_txt:
            prompt_lines.append(f"客户方法学（用户已确认）：{methodology_txt}")
        stakeholders_raw = brand_strategy.get("stakeholders") or []
        stakeholder_names: list[str] = []
        for s in stakeholders_raw[:10]:
            if isinstance(s, dict):
                name = _clean_text(s.get("name"), max_len=20)
                if name:
                    stakeholder_names.append(name)
            elif isinstance(s, str):
                name = _clean_text(s, max_len=20)
                if name:
                    stakeholder_names.append(name)
        if stakeholder_names:
            prompt_lines.append(
                "应然关注的相关方（用户战略推导）：" + "、".join(stakeholder_names[:8])
            )

    if content_kind == "profile_completion":
        prompt_lines.append("目标：生成用于补齐客户/项目固定资料的中文公开源查询词，优先官网、信息公开、年报、项目报告、合作方、服务对象规模、成效资料。")
    else:
        strategy = context.get("timelyResearchStrategy") if isinstance(context.get("timelyResearchStrategy"), dict) else {}
        if strategy:
            route_labels = [
                _clean_text(route.get("label"), max_len=24)
                for route in strategy.get("routes", []) or []
                if isinstance(route, dict) and route.get("label")
            ]
            atoms = _as_text_list(strategy.get("searchAtoms"), limit=10)
            gaps = _as_text_list(strategy.get("profileGaps"), limit=6)
            prompt_lines.append(
                f"对象画像可用度：{int(strategy.get('profileScore') or 0)}；"
                f"画像缺口：{'、'.join(gaps) if gaps else '暂无明显缺口'}。"
            )
            if atoms:
                prompt_lines.append("情报策略主题：" + "、".join(atoms[:8]))
            if route_labels:
                prompt_lines.append("监测路线：" + "、".join(_dedupe(route_labels, limit=8)))
        prompt_lines.append("目标：生成用于发现时效情报的中文公开源查询词，优先政策、采购招标、资助申报、监管、舆情、合作方动态、同类机构动作。")
    return object_name, "\n".join(line for line in prompt_lines if line.strip())


def _build_ai_intents(
    *,
    ai_service: object | None,
    scope: IntelligenceSearchScope,
    context: dict[str, object],
    content_kinds: list[str],
    input_hash: str,
    timestamp: str,
    cycle_hours: dict[str, int],
) -> tuple[list[GeneratedSearchIntent], list[str]]:
    if ai_service is None:
        return [], []
    intents: list[GeneratedSearchIntent] = []
    errors: list[str] = []
    excludes = _exclude_terms(context)
    inputs = [*_source_inputs(context), "ai_expansion"]
    for content_kind in content_kinds:
        title, prompt = _build_ai_prompt(context, content_kind)
        expires_at = (
            datetime.fromisoformat(timestamp)
            + timedelta(hours=cycle_hours.get(content_kind, PROFILE_TTL_HOURS if content_kind == "profile_completion" else TIMELY_TTL_HOURS))
        ).isoformat()
        try:
            suggest = getattr(ai_service, "suggest_topic_search_queries")
            queries = suggest(title=title, prompt=prompt, time_range="30_days")
        except Exception as exc:
            errors.append(f"{content_kind}:{exc}")
            continue
        for index, query in enumerate(_dedupe([str(item) for item in queries], limit=4), start=1):
            intents.append(
                _make_intent(
                    scope=scope,
                    content_kind=content_kind,
                    query=query,
                    reason="AI 补强：扩展对象语境、用户关注和公开源搜索表达",
                    priority=82 - index,
                    exclude_terms=excludes,
                    source_inputs=inputs,
                    input_hash=input_hash,
                    expires_at=expires_at,
                )
            )
    return intents, errors


def _cap_intents(intents: list[GeneratedSearchIntent]) -> list[GeneratedSearchIntent]:
    capped: list[GeneratedSearchIntent] = []
    limits = {
        "profile_completion": PROFILE_INTENT_LIMIT,
        "timely_intelligence": TIMELY_INTENT_LIMIT,
    }
    for content_kind in CONTENT_KINDS:
        kind_items = [item for item in intents if item.content_kind == content_kind and item.query]
        kind_items.sort(key=lambda item: (-item.priority, len(item.query), item.query))
        seen: set[str] = set()

        # ★ 优先保留 AI (brand_strategy 注入) 生成的查询词. 这些是基于用户上传的 strategy.md /
        # methodology.md 抽出来的"战略锐词" (县教育局/心智素养/县域复制 等), 比规则引擎的
        # "项目 × 行政区"机械笛卡尔积更命中真实战略, 不能被规则泛词挤掉. 上限 6 条防止 LLM 跑偏.
        ai_items = [item for item in kind_items if "ai_expansion" in (item.source_inputs or ())]
        for ai_item in ai_items[:6]:
            key = re.sub(r"\s+", "", ai_item.query).lower()
            if key in seen:
                continue
            seen.add(key)
            capped.append(ai_item)
            if sum(1 for existing in capped if existing.content_kind == content_kind) >= limits.get(content_kind, 12):
                break

        if content_kind == "timely_intelligence":
            for route_label, _route_terms in TIMELY_SEARCH_ROUTES:
                route_key = f"timely_route:{route_label}"
                route_item = next((item for item in kind_items if route_key in item.source_inputs), None)
                if not route_item:
                    continue
                key = re.sub(r"\s+", "", route_item.query).lower()
                if key in seen:
                    continue
                seen.add(key)
                capped.append(route_item)
                if sum(1 for existing in capped if existing.content_kind == content_kind) >= limits.get(content_kind, 12):
                    break

        for item in kind_items:
            key = re.sub(r"\s+", "", item.query).lower()
            if key in seen:
                continue
            seen.add(key)
            capped.append(item)
            if sum(1 for existing in capped if existing.content_kind == content_kind) >= limits.get(content_kind, 12):
                break
    return capped


def _persist_intents(db: Database, intents: list[GeneratedSearchIntent], *, scope: IntelligenceSearchScope, content_kinds: list[str], input_hash: str) -> list[GeneratedSearchIntent]:
    timestamp = now_iso()
    saved: list[GeneratedSearchIntent] = []
    for item in intents:
        existing = db.fetchone(
            """
            SELECT id, created_at
            FROM intelligence_search_intents
            WHERE scope_type = ? AND scope_id = ? AND content_kind = ? AND query = ?
            """,
            (item.scope_type, item.scope_id, item.content_kind, item.query),
        )
        intent_id = str(existing["id"]) if existing else item.id
        created_at = str(existing["created_at"]) if existing else timestamp
        db.execute(
            """
            INSERT INTO intelligence_search_intents(
                id, scope_type, scope_id, client_id, project_module_id, content_kind,
                query, exclude_terms_json, source_inputs_json, reason, priority,
                status, input_hash, expires_at, generator_version, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_type, scope_id, content_kind, query) DO UPDATE SET
                client_id = excluded.client_id,
                project_module_id = excluded.project_module_id,
                exclude_terms_json = excluded.exclude_terms_json,
                source_inputs_json = excluded.source_inputs_json,
                reason = excluded.reason,
                priority = excluded.priority,
                status = excluded.status,
                input_hash = excluded.input_hash,
                expires_at = excluded.expires_at,
                generator_version = excluded.generator_version,
                updated_at = excluded.updated_at
            """,
            (
                intent_id,
                item.scope_type,
                item.scope_id,
                item.client_id,
                item.project_module_id,
                item.content_kind,
                item.query,
                to_json(item.exclude_terms),
                to_json(item.source_inputs),
                item.reason,
                item.priority,
                item.status,
                item.input_hash,
                item.expires_at,
                item.generator_version,
                created_at,
                timestamp,
            ),
        )
        item.id = intent_id
        saved.append(item)

    for content_kind in content_kinds:
        active_queries = [item.query for item in saved if item.content_kind == content_kind]
        if not active_queries:
            continue
        placeholders = ",".join(["?"] * len(active_queries))
        db.execute(
            f"""
            UPDATE intelligence_search_intents
            SET status = 'stale', updated_at = ?
            WHERE scope_type = ?
              AND scope_id = ?
              AND content_kind = ?
              AND input_hash <> ?
              AND query NOT IN ({placeholders})
            """,
            (timestamp, scope.scope_type, scope.scope_id, content_kind, input_hash, *active_queries),
        )
    return saved


def generate_intelligence_search_intents(
    db: Database,
    ai_service: object | None,
    *,
    scope_type: str,
    scope_id: str,
    content_kind: str | None = None,
    force: bool = False,
) -> SearchIntentGenerationResult:
    scope = resolve_intelligence_search_scope(db, scope_type=scope_type, scope_id=scope_id)
    content_kinds = [content_kind] if content_kind in CONTENT_KINDS else list(CONTENT_KINDS)
    context = _collect_context(db, scope)
    if "timely_intelligence" in content_kinds:
        context["timelyResearchStrategy"] = build_timely_research_strategy(
            db,
            scope_type=scope.scope_type,
            scope_id=scope.scope_id,
            client_id=scope.client_id,
            project_module_id=scope.project_module_id,
            display_name=scope.display_name,
        ).as_payload()

    # 用户上传的 strategy.md / methodology.md → brand_strategy_extractor 抽取的结构化结果
    # 注入到 context 给 _build_ai_prompt 用. 没抽取 / 抽取为空 时跳过, fallback 到旧 prompt
    if scope.client_id:
        try:
            from app.services.brand_strategy_extractor import get_brand_strategy_extract
            client_scope = db.fetchone(
                """SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
                     FROM clients c
                     JOIN sandboxes s ON s.id = c.sandbox_id
                    WHERE c.id = ?""",
                (scope.client_id,),
            )
            extract = (
                get_brand_strategy_extract(
                    db,
                    client_id=scope.client_id,
                    sandbox_id=str(client_scope["sandbox_id"] or ""),
                    organization_id=str(client_scope["organization_id"] or ""),
                )
                if client_scope is not None
                else None
            )
            if extract and (
                (extract.get("strategicObjective") or "").strip()
                or (extract.get("methodology") or "").strip()
            ):
                context["brandStrategy"] = extract
        except Exception:
            pass  # brand_strategy 失败不阻塞情报站主链
    input_hash = _context_hash(context, content_kinds)
    timestamp = now_iso()
    cycle_hours = {kind: _refresh_cycle_hours(db, kind) for kind in CONTENT_KINDS}
    if not force:
        existing_rows = db.fetchall(
            """
            SELECT *
            FROM intelligence_search_intents
            WHERE scope_type = ?
              AND scope_id = ?
              AND content_kind IN ({})
              AND input_hash = ?
              AND status = 'ready'
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY content_kind ASC, priority DESC, updated_at DESC
            """.format(",".join(["?"] * len(content_kinds))),
            (scope.scope_type, scope.scope_id, *content_kinds, input_hash, timestamp),
        )
        counts = {kind: 0 for kind in content_kinds}
        for row in existing_rows:
            counts[str(row["content_kind"] or "")] = counts.get(str(row["content_kind"] or ""), 0) + 1
        if existing_rows and all(counts.get(kind, 0) >= 4 for kind in content_kinds):
            return SearchIntentGenerationResult(
                scope=scope,
                intents=[_intent_from_row(row) for row in existing_rows],
                status="ready",
                input_hash=input_hash,
                errors=[],
            )

    rule_intents = _build_rule_intents(
        scope=scope,
        context=context,
        content_kinds=content_kinds,
        input_hash=input_hash,
        timestamp=timestamp,
        cycle_hours=cycle_hours,
    )
    ai_intents, errors = _build_ai_intents(
        ai_service=ai_service,
        scope=scope,
        context=context,
        content_kinds=content_kinds,
        input_hash=input_hash,
        timestamp=timestamp,
        cycle_hours=cycle_hours,
    )
    saved = _persist_intents(
        db,
        _cap_intents([*rule_intents, *ai_intents]),
        scope=scope,
        content_kinds=content_kinds,
        input_hash=input_hash,
    )
    return SearchIntentGenerationResult(
        scope=scope,
        intents=saved,
        status="ready" if saved else "failed",
        input_hash=input_hash,
        errors=errors,
    )


def _intent_from_row(row) -> GeneratedSearchIntent:
    return GeneratedSearchIntent(
        id=str(row["id"] or ""),
        scope_type=str(row["scope_type"] or ""),
        scope_id=str(row["scope_id"] or ""),
        client_id=str(row["client_id"] or ""),
        project_module_id=str(row["project_module_id"] or "") or None,
        content_kind=str(row["content_kind"] or ""),
        query=str(row["query"] or ""),
        exclude_terms=_as_text_list(_safe_json(str(row["exclude_terms_json"] or "[]"), []), limit=20),
        source_inputs=_as_text_list(_safe_json(str(row["source_inputs_json"] or "[]"), []), limit=20),
        reason=str(row["reason"] or ""),
        priority=int(row["priority"] or 0),
        status=str(row["status"] or "ready"),
        input_hash=str(row["input_hash"] or ""),
        expires_at=str(row["expires_at"] or ""),
        generator_version=str(row["generator_version"] or GENERATOR_VERSION),
    )


def _fetch_public_search_samples(query: str, *, timeout_seconds: float = 8.0) -> list[dict[str, str]]:
    return [
        {"title": item.title, "url": item.url}
        for item in search_public_web(query, max_results=5, timeout_seconds=timeout_seconds)
    ]


def run_intelligence_search_diagnostic(
    db: Database,
    *,
    scope: IntelligenceSearchScope,
    intents: list[GeneratedSearchIntent],
    trigger_source: str = "manual",
    providers: list[str] | None = None,
    max_intents: int = 6,
    sample_fetcher: Callable[[str], list[dict[str, str]]] | None = None,
) -> list[SearchDiagnosticResult]:
    selected_providers = providers or ["public_search_cn"]
    fetcher = sample_fetcher or _fetch_public_search_samples
    selected = sorted(intents, key=lambda item: (-item.priority, item.content_kind, item.query))[:max_intents]
    results: list[SearchDiagnosticResult] = []
    timestamp = now_iso()
    for intent in selected:
        for provider in selected_providers:
            started = time.perf_counter()
            raw_samples: list[dict[str, str]] = []
            status = "success"
            failure_reason = ""
            try:
                raw_samples = fetcher(intent.query)
            except Exception as exc:
                status = "failed"
                failure_reason = _clean_text(exc, max_len=240)
            deduped: list[dict[str, str]] = []
            seen_urls: set[str] = set()
            for hit in raw_samples:
                title = _clean_text(hit.get("title"), max_len=180)
                url = _clean_text(hit.get("url"), max_len=320)
                if not title or not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                deduped.append({"title": title, "url": url})
                if len(deduped) >= 3:
                    break
            if status == "success" and not deduped:
                status = "no_results"
            duration_ms = int((time.perf_counter() - started) * 1000)
            result = SearchDiagnosticResult(
                intent_id=intent.id,
                query=intent.query,
                content_kind=intent.content_kind,
                status=status,
                provider=provider,
                raw_count=len(raw_samples),
                deduped_count=len(seen_urls),
                sample_hits=deduped,
                failure_reason=failure_reason,
                duration_ms=duration_ms,
            )
            db.execute(
                """
                INSERT INTO intelligence_search_diagnostics(
                    id, scope_type, scope_id, client_id, project_module_id, content_kind,
                    intent_id, query, trigger_source, provider, status, raw_count,
                    deduped_count, sample_hits_json, failure_reason, duration_ms, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _new_id("isdiag"),
                    scope.scope_type,
                    scope.scope_id,
                    scope.client_id,
                    scope.project_module_id,
                    intent.content_kind,
                    intent.id,
                    intent.query,
                    trigger_source,
                    provider,
                    status,
                    len(raw_samples),
                    len(seen_urls),
                    to_json(deduped),
                    failure_reason,
                    duration_ms,
                    timestamp,
                ),
            )
            results.append(result)
    return results


def select_enrichment_seed_queries(
    scope: IntelligenceSearchScope,
    intents: list[GeneratedSearchIntent],
    diagnostics: list[SearchDiagnosticResult] | None = None,
    *,
    limit: int = 8,
) -> EnrichmentSeedSelection:
    success_by_query = {
        result.query: result
        for result in diagnostics or []
        if result.status in {"success", "no_results"} or result.deduped_count > 0
    }
    ordered = sorted(intents, key=lambda item: (-item.priority, item.content_kind, item.query))
    selected: list[str] = []
    for item in ordered:
        if diagnostics and item.query not in success_by_query and item.priority < 90:
            continue
        if item.query not in selected:
            selected.append(item.query)
        if len(selected) >= limit:
            break
    if len(selected) < min(limit, 4):
        for item in ordered:
            if item.query not in selected:
                selected.append(item.query)
            if len(selected) >= limit:
                break
    gaps = _dedupe(
        [
            item.reason
            for item in ordered
            if item.content_kind == "profile_completion"
            and item.reason
            and not item.reason.startswith("AI 补强")
        ],
        limit=8,
    )
    if not gaps:
        gaps = [
            "登记信息、信息公开、年报或官网资料",
            "项目介绍、服务对象规模、执行方法和合作方",
            "项目成效、公开报告和仍需用户补充的信息",
        ]
    return EnrichmentSeedSelection(seed_queries=selected, gaps=gaps)


def get_search_intent_status_for_scope(
    db: Database,
    *,
    scope_type: str,
    scope_id: str,
) -> tuple[str, str | None]:
    normalized_type = _normalize_scope_type(scope_type)
    normalized_id = str(scope_id or "").strip()
    rows = db.fetchall(
        """
        SELECT status, expires_at, updated_at
        FROM intelligence_search_intents
        WHERE scope_type = ? AND scope_id = ?
        ORDER BY updated_at DESC
        """,
        (normalized_type, normalized_id),
    )
    if not rows:
        return "missing", "搜索意图尚未生成，下一次补全互联网资料时会先生成关键词/搜索意图。"
    statuses = {str(row["status"] or "ready") for row in rows}
    if "running" in statuses:
        return "running", "搜索意图正在刷新，列表内容可能短暂落后。"
    if "failed" in statuses:
        return "failed", "搜索意图生成或诊断失败，当前会退回规则关键词。"
    current = now_iso()
    if "stale" in statuses or any(str(row["expires_at"] or "") and str(row["expires_at"]) <= current for row in rows):
        return "stale", "搜索意图已过期或底层资料已变化，建议刷新互联网资料补全。"
    return "ready", None
