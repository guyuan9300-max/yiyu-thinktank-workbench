"""工作空间隔离的品牌镜像分析。

品牌语料和用户确认的战略是权威输入；本模块只生成可重建快照。模型执行前
冻结输入清单，执行后在同一写事务中重新授权并重建清单。任何工作空间切换、
语料更新、网站评测更新或战略更新都会让迟到结果失效。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from app.db import Database

logger = logging.getLogger(__name__)

MIN_WORD_CLOUD_ITEMS = 10
MAX_WORD_CLOUD_ITEMS = 50


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().replace(microsecond=0).isoformat()


def _new_id() -> str:
    return "bms_" + secrets.token_hex(5)


def _sha256_text(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _manifest_sha256(value: Any) -> str:
    return _sha256_text(_canonical_json(value))


def _normalize_excerpt(raw: str, *, limit: int = 520) -> str:
    return re.sub(r"\s+", " ", (raw or "").strip())[:limit]


def _safe_json(text: Any, fallback: Any) -> Any:
    try:
        return json.loads(str(text or ""))
    except (ValueError, TypeError):
        return fallback


@dataclass(frozen=True)
class BrandMirrorSnapshot:
    snapshot_id: str
    client_id: str
    corpus_doc_count: int
    corpus_char_count: int
    website_audit_id: str | None
    source_input_manifest_sha256: str
    model_request_sha256: str
    source_strategy_revision: int
    self_presentation: list[dict[str, Any]]
    blindspots: list[dict[str, Any]]
    consistency: str
    media_coverage: list[dict[str, Any]]
    partners: list[dict[str, Any]]
    word_cloud: list[dict[str, Any]]
    stakeholder_perceivability: list[dict[str, Any]]
    strategy_alignment_score: int | None
    llm_model: str
    error: str | None
    created_at: str


def _collect_corpus(
    db: Database,
    client_id: str,
    *,
    organization_id: str,
) -> list[dict[str, Any]]:
    """Read only active official-corpus rows owned by the already-scoped client."""

    rows = db.fetchall(
        """
        SELECT d.id, d.title, d.kind, d.source, d.excerpt, d.path,
               COALESCE(d.source_revision_no, 1) AS source_revision_no,
               COALESCE(d.organization_id, '') AS organization_id
          FROM documents d
         WHERE d.client_id = ?
           AND d.content_domain = 'brand_official_corpus'
           AND COALESCE(d.lifecycle_status, 'active') = 'active'
           AND (COALESCE(d.organization_id, '') = '' OR d.organization_id = ?)
         ORDER BY d.id
        """,
        (client_id, organization_id),
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        title = str(row["title"] or "").strip()
        excerpt = _normalize_excerpt(str(row["excerpt"] or ""))
        if not title or not excerpt:
            continue
        kind = str(row["kind"] or "")
        path = str(row["path"] or "")
        source_label = (
            "微信公众号"
            if kind == "wechat_excerpt"
            else "百度百科"
            if "baike.baidu.com" in path
            else "中国发展简报"
            if "chinadevelopmentbrief" in path
            else "全思案例"
            if "quansitech" in path
            else str(row["source"] or "").strip()
            or "官网"
        )
        items.append(
            {
                "id": str(row["id"]),
                "title": title,
                "sourceLabel": source_label,
                "excerpt": excerpt,
                "sourceRevision": int(row["source_revision_no"] or 1),
                "titleSha256": _sha256_text(title),
                "excerptSha256": _sha256_text(excerpt),
            }
        )
    return items


def _latest_website_audit(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> dict[str, Any] | None:
    row = db.fetchone(
        """
        SELECT id, target_url, final_url, performance, accessibility,
               best_practices, seo, mobile_friendly,
               downloadable_docs_count, fetched_at
          FROM website_audit_snapshots
         WHERE client_id = ? AND sandbox_id = ? AND organization_id = ?
         ORDER BY created_at DESC, id DESC
         LIMIT 1
        """,
        (client_id, sandbox_id, organization_id),
    )
    if not row:
        return None
    return {
        "id": str(row["id"]),
        "targetUrl": str(row["target_url"] or ""),
        "finalUrl": str(row["final_url"] or ""),
        "scores": {
            "performance": row["performance"],
            "accessibility": row["accessibility"],
            "bestPractices": row["best_practices"],
            "seo": row["seo"],
        },
        "mobileFriendly": bool(row["mobile_friendly"]),
        "downloadableDocsCount": int(row["downloadable_docs_count"] or 0),
        "fetchedAt": str(row["fetched_at"] or ""),
    }


def _confirmed_strategy(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> dict[str, Any] | None:
    from app.services.brand_strategy_extractor import get_brand_strategy_extract

    extract = get_brand_strategy_extract(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    if (
        not extract
        or extract.get("isStale")
        or extract.get("error")
        or not extract.get("confirmedAt")
        or not extract.get("stakeholders")
    ):
        return None
    return extract


def _prepare_inputs(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> dict[str, Any]:
    items = _collect_corpus(
        db,
        client_id,
        organization_id=organization_id,
    )
    website_audit = _latest_website_audit(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    strategy = _confirmed_strategy(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    manifest = {
        "contract": "brand_mirror_input_manifest_v1",
        "scope": {
            "sandboxId": sandbox_id,
            "organizationId": organization_id,
            "clientId": client_id,
        },
        "corpus": [
            {
                "id": item["id"],
                "sourceRevision": item["sourceRevision"],
                "titleSha256": item["titleSha256"],
                "excerptSha256": item["excerptSha256"],
            }
            for item in items
        ],
        "websiteAudit": website_audit or {},
        "confirmedStrategy": (
            {
                "revision": int(strategy["revision"]),
                "updatedAt": str(strategy.get("updatedAt") or ""),
                "sourceStrategyMdHash": str(
                    strategy.get("sourceStrategyMdHash") or ""
                ),
                "sourceMethodologyMdHash": str(
                    strategy.get("sourceMethodologyMdHash") or ""
                ),
                "strategicObjectiveSha256": _sha256_text(
                    str(strategy.get("strategicObjective") or "")
                ),
                "methodologySha256": _sha256_text(
                    str(strategy.get("methodology") or "")
                ),
                "stakeholdersSha256": _manifest_sha256(
                    strategy.get("stakeholders") or []
                ),
            }
            if strategy
            else {}
        ),
    }
    return {
        "items": items,
        "websiteAudit": website_audit,
        "strategy": strategy,
        "manifest": manifest,
        "manifestSha256": _manifest_sha256(manifest),
    }


def _build_prompt(
    *,
    client_name: str,
    items: list[dict[str, Any]],
    website_audit: dict[str, Any] | None,
    strategy: dict[str, Any] | None,
) -> str:
    corpus_lines = [
        (
            f"[{index}] 来源={item['sourceLabel']} | 标题: {item['title']}\n"
            f"  摘要: {item['excerpt']}"
        )
        for index, item in enumerate(items, 1)
    ]
    audit_text = ""
    if website_audit:
        scores = website_audit["scores"]
        audit_text = (
            "\n\n## 网站客观指标\n"
            f"- Performance: {scores.get('performance')}\n"
            f"- Accessibility: {scores.get('accessibility')}\n"
            f"- Best Practices: {scores.get('bestPractices')}\n"
            f"- SEO: {scores.get('seo')}\n"
            f"- 移动端友好: {'是' if website_audit.get('mobileFriendly') else '否'}\n"
            f"- 可下载文档数: {website_audit.get('downloadableDocsCount', 0)}\n"
        )
    strategy_text = ""
    if strategy:
        stakeholder_lines = []
        for stakeholder in strategy.get("stakeholders") or []:
            stakeholder_lines.append(
                f"- {stakeholder.get('name')}: 应传达={stakeholder.get('coreMessage')}; "
                f"期望动作={stakeholder.get('desiredAction')}"
            )
        strategy_text = (
            "\n\n## 已由咨询师确认的战略锚点\n"
            f"- 战略主张: {strategy.get('strategicObjective')}\n"
            f"- 方法学: {strategy.get('methodology')}\n"
            + "\n".join(stakeholder_lines)
        )

    return f"""请基于「{client_name}」的下列公开语料生成品牌镜像。

输出严格 JSON，字段：
- self_presentation: 1-7 项，每项 label/score/rationale。
- blindspots: 0-4 项，每项 label/rationale；只写有证据支持的疑似缺口。
- consistency: 60-200 字。
- media_coverage: 0-8 项，每项 source/tone/summary。
- partners: 0-10 项，每项 name/type/evidence。
- word_cloud: 10-50 个不重复、确实出现在语料中的词，每项
  word/weight/tone/source_diversity；宁可少于 50，也不能凑词。
- stakeholder_perceivability: 仅当下方有“已由咨询师确认的战略锚点”时填写。
  必须与锚点中的每一个利益相关方一一对应，不增不减。每项为
  name/score/covered/gap/commentary。score 是公开语料对其核心信息的承载度
  0-100；covered 和 gap 是短语数组；commentary 必须明确证据边界。
  没有确认战略时返回 []。

tone 只能为 positive/neutral/negative。所有判断只能来自给定语料；资料不足
就返回空数组或低分并说明缺口，禁止补充常识、历史记忆或虚构事实。

## 公开语料
{chr(10).join(corpus_lines)}
{audit_text}
{strategy_text}"""


_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "self_presentation",
        "blindspots",
        "consistency",
        "media_coverage",
        "partners",
        "word_cloud",
        "stakeholder_perceivability",
    ],
    "properties": {
        "self_presentation": {
            "type": "array",
            "maxItems": 7,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "score", "rationale"],
                "properties": {
                    "label": {"type": "string"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "rationale": {"type": "string"},
                },
            },
        },
        "blindspots": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "rationale"],
                "properties": {
                    "label": {"type": "string"},
                    "rationale": {"type": "string"},
                },
            },
        },
        "consistency": {"type": "string"},
        "media_coverage": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["source", "tone", "summary"],
                "properties": {
                    "source": {"type": "string"},
                    "tone": {
                        "type": "string",
                        "enum": ["positive", "neutral", "negative"],
                    },
                    "summary": {"type": "string"},
                },
            },
        },
        "partners": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "type", "evidence"],
                "properties": {
                    "name": {"type": "string"},
                    "type": {
                        "type": "string",
                        "enum": [
                            "foundation",
                            "corporate",
                            "government",
                            "media",
                            "academic",
                            "other",
                        ],
                    },
                    "evidence": {"type": "string"},
                },
            },
        },
        "word_cloud": {
            "type": "array",
            "minItems": MIN_WORD_CLOUD_ITEMS,
            "maxItems": MAX_WORD_CLOUD_ITEMS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["word", "weight", "tone", "source_diversity"],
                "properties": {
                    "word": {"type": "string"},
                    "weight": {"type": "integer", "minimum": 1, "maximum": 100},
                    "tone": {
                        "type": "string",
                        "enum": ["positive", "neutral", "negative"],
                    },
                    "source_diversity": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                    },
                },
            },
        },
        "stakeholder_perceivability": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "name",
                    "score",
                    "covered",
                    "gap",
                    "commentary",
                ],
                "properties": {
                    "name": {"type": "string"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "covered": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "gap": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "commentary": {"type": "string"},
                },
            },
        },
    },
}


def _coerce_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*```$", "", text)
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    raise ValueError("模型没有返回 JSON 对象")


def _tone(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in {"positive", "neutral", "negative"}:
        raise ValueError("invalid_tone")
    return normalized


def _bounded_int(
    value: Any,
    *,
    minimum: int,
    maximum: int,
    default: int,
) -> int:
    """Tolerate common model labels without letting them escape field bounds."""
    if isinstance(value, bool):
        number = int(value)
    elif isinstance(value, (int, float)):
        number = int(value)
    else:
        text = str(value or "").strip().lower()
        semantic_ratio = {
            "高": 0.8,
            "较高": 0.7,
            "high": 0.8,
            "中": 0.5,
            "中等": 0.5,
            "medium": 0.5,
            "低": 0.2,
            "较低": 0.3,
            "low": 0.2,
        }.get(text)
        if semantic_ratio is not None:
            number = int(
                minimum + (maximum - minimum) * semantic_ratio + 0.5
            )
        else:
            numeric = re.search(r"-?\d+(?:\.\d+)?", text)
            number = int(float(numeric.group(0))) if numeric else default
    return max(minimum, min(maximum, number))


def _string_list(value: Any, *, limit: int = 8, item_limit: int = 80) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        str(item).strip()[:item_limit]
        for item in value
        if str(item or "").strip()
    ][:limit]


def _sanitize_self_presentation(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in value[:7]:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip()
        rationale = str(entry.get("rationale") or "").strip()
        if not label or not rationale:
            continue
        result.append(
            {
                "label": label[:40],
                "score": _bounded_int(
                    entry.get("score"),
                    minimum=0,
                    maximum=100,
                    default=0,
                ),
                "rationale": rationale[:240],
            }
        )
    return result


def _sanitize_blindspots(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        {
            "label": str(entry.get("label") or "").strip()[:60],
            "rationale": str(entry.get("rationale") or "").strip()[:240],
        }
        for entry in value[:4]
        if isinstance(entry, dict)
        and str(entry.get("label") or "").strip()
        and str(entry.get("rationale") or "").strip()
    ]


def _sanitize_media(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in value[:8]:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("source") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        if source and summary:
            result.append(
                {
                    "source": source[:80],
                    "tone": _tone(entry.get("tone")),
                    "summary": summary[:300],
                }
            )
    return result


def _sanitize_partners(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    allowed_types = {"foundation", "corporate", "government", "media", "academic", "other"}
    result: list[dict[str, Any]] = []
    for entry in value[:10]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        evidence = str(entry.get("evidence") or "").strip()
        partner_type = str(entry.get("type") or "other").strip().lower()
        if name and evidence:
            result.append(
                {
                    "name": name[:80],
                    "type": partner_type if partner_type in allowed_types else "other",
                    "evidence": evidence[:300],
                }
            )
    return result


def _sanitize_word_cloud(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in value[:MAX_WORD_CLOUD_ITEMS]:
        if not isinstance(entry, dict):
            continue
        word = str(entry.get("word") or "").strip()
        if not word or word in seen or len(word) > 20:
            continue
        seen.add(word)
        result.append(
            {
                "word": word,
                "weight": _bounded_int(
                    entry.get("weight"),
                    minimum=1,
                    maximum=100,
                    default=1,
                ),
                "tone": _tone(entry.get("tone")),
                "sourceDiversity": _bounded_int(
                    entry.get("source_diversity"),
                    minimum=1,
                    maximum=20,
                    default=1,
                ),
            }
        )
    return result


def _tier_for_score(score: int) -> str:
    if score >= 70:
        return "covered"
    if score >= 35:
        return "partial"
    return "missing"


def _sanitize_perceivability(
    value: Any,
    *,
    strategy: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    expected = [
        str(item.get("name") or "").strip()
        for item in ((strategy or {}).get("stakeholders") or [])
    ]
    if not expected:
        if value not in (None, []):
            raise ValueError("perceivability_without_confirmed_strategy")
        return []
    if not isinstance(value, list):
        raise ValueError("perceivability_missing")
    by_name: dict[str, dict[str, Any]] = {}
    for entry in value:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if name in by_name:
            raise ValueError("duplicate_stakeholder_perceivability")
        if name:
            by_name[name] = entry
    if set(by_name) != set(expected) or len(expected) != len(set(expected)):
        raise ValueError("stakeholder_perceivability_identity_mismatch")
    result: list[dict[str, Any]] = []
    for name in expected:
        entry = by_name[name]
        score = _bounded_int(
            entry.get("score"),
            minimum=0,
            maximum=100,
            default=0,
        )
        commentary = str(entry.get("commentary") or "").strip()
        if not commentary:
            raise ValueError("stakeholder_perceivability_commentary_missing")
        result.append(
            {
                "name": name,
                "tier": _tier_for_score(score),
                "score": score,
                "covered": _string_list(entry.get("covered")),
                "gap": _string_list(entry.get("gap")),
                "commentary": commentary[:400],
            }
        )
    return result


def _compact_evidence_text(value: str) -> str:
    return re.sub(r"[\s\W_]+", "", value or "", flags=re.UNICODE).lower()


def _assert_claim_tokens_are_grounded(
    *,
    items: list[dict[str, Any]],
    word_cloud: list[dict[str, Any]],
    media_coverage: list[dict[str, Any]],
    partners: list[dict[str, Any]],
    perceivability: list[dict[str, Any]],
) -> None:
    evidence = _compact_evidence_text(
        "\n".join(
            f"{item['sourceLabel']} {item['title']} {item['excerpt']}"
            for item in items
        )
    )
    unsupported: list[str] = []
    for item in word_cloud:
        if _compact_evidence_text(str(item["word"])) not in evidence:
            unsupported.append(f"word:{item['word']}")
    for item in media_coverage:
        if _compact_evidence_text(str(item["source"])) not in evidence:
            unsupported.append(f"media:{item['source']}")
    for item in partners:
        if _compact_evidence_text(str(item["name"])) not in evidence:
            unsupported.append(f"partner:{item['name']}")
    for evaluation in perceivability:
        for covered in evaluation["covered"]:
            if _compact_evidence_text(str(covered)) not in evidence:
                unsupported.append(
                    f"covered:{evaluation['name']}:{covered}"
                )
    if unsupported:
        raise ValueError(
            "ungrounded_claim_tokens:" + ",".join(unsupported[:12])
        )


def run_brand_mirror_analysis(
    db: Database,
    ai_service: Any,
    *,
    client_id: str,
    client_name: str,
    sandbox_id: str,
    organization_id: str,
    authorize_before_persist: Callable[[], None] | None = None,
) -> BrandMirrorSnapshot:
    if ai_service is None or not hasattr(
        ai_service,
        "_qwen_generate_structured_streaming",
    ):
        raise RuntimeError("AI 服务不可用，无法生成品牌镜像")

    prepared = _prepare_inputs(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    items = prepared["items"]
    if not items:
        raise ValueError("尚无官方公开语料，请先配置官方渠道并完成抓取")

    prompt = _build_prompt(
        client_name=client_name,
        items=items,
        website_audit=prepared["websiteAudit"],
        strategy=prepared["strategy"],
    )
    system_instruction = (
        "你是公益机构品牌评估顾问。严格以请求内语料为唯一证据，"
        "不得使用记忆补全。只输出满足字段约束的 JSON。"
    )
    model_parameters = {
        "timeout_seconds": 240.0,
        "max_tokens": 7000,
        "temperature": 0.2,
        "top_p": 0.8,
        "enable_thinking": False,
        "use_native_json_schema": False,
    }
    model_request_sha256 = _manifest_sha256(
        {
            "contract": "brand_mirror_model_request_v1",
            "model": "qwen3-vl:32b",
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": prompt},
            ],
            "responseSchema": _RESPONSE_SCHEMA,
            "parameters": model_parameters,
            "inputManifestSha256": prepared["manifestSha256"],
        }
    )
    try:
        raw = ai_service._qwen_generate_structured_streaming(
            prompt=prompt,
            system_instruction=system_instruction,
            response_schema=_RESPONSE_SCHEMA,
            **model_parameters,
        )
        payload = _coerce_payload(raw)
        self_presentation = _sanitize_self_presentation(
            payload.get("self_presentation")
        )
        blindspots = _sanitize_blindspots(payload.get("blindspots"))
        consistency = str(payload.get("consistency") or "").strip()[:500]
        media_coverage = _sanitize_media(payload.get("media_coverage"))
        partners = _sanitize_partners(payload.get("partners"))
        word_cloud = _sanitize_word_cloud(payload.get("word_cloud"))
        perceivability = _sanitize_perceivability(
            payload.get("stakeholder_perceivability"),
            strategy=prepared["strategy"],
        )
        _assert_claim_tokens_are_grounded(
            items=items,
            word_cloud=word_cloud,
            media_coverage=media_coverage,
            partners=partners,
            perceivability=perceivability,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[brand-mirror] model output rejected client=%s: %s", client_id, exc)
        raise RuntimeError(f"品牌镜像模型结果不可用: {str(exc)[:300]}") from exc

    invalid: list[str] = []
    if not self_presentation:
        invalid.append("self_presentation_empty")
    if not consistency:
        invalid.append("consistency_empty")
    if not MIN_WORD_CLOUD_ITEMS <= len(word_cloud) <= MAX_WORD_CLOUD_ITEMS:
        invalid.append("word_cloud_count")
    if invalid:
        raise RuntimeError("品牌镜像模型结果不完整: " + ",".join(invalid))

    alignment_score = (
        round(sum(item["score"] for item in perceivability) / len(perceivability))
        if perceivability
        else None
    )
    snapshot_id = _new_id()
    created_at = _now_iso()
    total_chars = sum(len(item["excerpt"]) for item in items)

    def _persist(conn: Any) -> None:
        if authorize_before_persist is not None:
            authorize_before_persist()
        current = _prepare_inputs(
            db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )
        if current["manifestSha256"] != prepared["manifestSha256"]:
            raise RuntimeError("brand_mirror_source_changed_during_analysis")
        conn.execute(
            """
            INSERT INTO brand_mirror_snapshots (
                id, client_id, sandbox_id, organization_id,
                corpus_doc_count, corpus_char_count, website_audit_id,
                source_input_manifest_json, source_input_manifest_sha256,
                model_request_sha256, source_strategy_revision,
                self_presentation_json, blindspots_json, consistency_text,
                media_coverage_json, partners_json, word_cloud_json,
                stakeholder_perceivability_json, strategy_alignment_score,
                llm_model, llm_raw_json, error, created_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?
            )
            """,
            (
                snapshot_id,
                client_id,
                sandbox_id,
                organization_id,
                len(items),
                total_chars,
                (prepared["websiteAudit"] or {}).get("id"),
                _canonical_json(prepared["manifest"]),
                prepared["manifestSha256"],
                model_request_sha256,
                int((prepared["strategy"] or {}).get("revision") or 0),
                _canonical_json(self_presentation),
                _canonical_json(blindspots),
                consistency,
                _canonical_json(media_coverage),
                _canonical_json(partners),
                _canonical_json(word_cloud),
                _canonical_json(perceivability),
                alignment_score,
                "qwen3-vl:32b",
                _canonical_json(payload)[:200000],
                created_at,
            ),
        )

    db.run_in_transaction(_persist)
    return BrandMirrorSnapshot(
        snapshot_id=snapshot_id,
        client_id=client_id,
        corpus_doc_count=len(items),
        corpus_char_count=total_chars,
        website_audit_id=(prepared["websiteAudit"] or {}).get("id"),
        source_input_manifest_sha256=prepared["manifestSha256"],
        model_request_sha256=model_request_sha256,
        source_strategy_revision=int(
            (prepared["strategy"] or {}).get("revision") or 0
        ),
        self_presentation=self_presentation,
        blindspots=blindspots,
        consistency=consistency,
        media_coverage=media_coverage,
        partners=partners,
        word_cloud=word_cloud,
        stakeholder_perceivability=perceivability,
        strategy_alignment_score=alignment_score,
        llm_model="qwen3-vl:32b",
        error=None,
        created_at=created_at,
    )


def latest_brand_mirror_snapshot(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> dict[str, Any] | None:
    row = db.fetchone(
        """
        SELECT id, corpus_doc_count, corpus_char_count, website_audit_id,
               source_input_manifest_sha256, model_request_sha256,
               source_strategy_revision,
               self_presentation_json, blindspots_json, consistency_text,
               media_coverage_json, partners_json, word_cloud_json,
               stakeholder_perceivability_json, strategy_alignment_score,
               llm_model, error, created_at
          FROM brand_mirror_snapshots
         WHERE client_id = ? AND sandbox_id = ? AND organization_id = ?
           AND COALESCE(error, '') = ''
         ORDER BY created_at DESC, id DESC
         LIMIT 1
        """,
        (client_id, sandbox_id, organization_id),
    )
    if not row:
        return None
    current = _prepare_inputs(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    stored_manifest = str(row["source_input_manifest_sha256"] or "")
    return {
        "id": str(row["id"]),
        "corpusDocCount": int(row["corpus_doc_count"] or 0),
        "corpusCharCount": int(row["corpus_char_count"] or 0),
        "websiteAuditId": row["website_audit_id"],
        "sourceInputManifestSha256": stored_manifest,
        "modelRequestSha256": str(row["model_request_sha256"] or ""),
        "sourceStrategyRevision": int(row["source_strategy_revision"] or 0),
        "selfPresentation": _safe_json(row["self_presentation_json"], []),
        "blindspots": _safe_json(row["blindspots_json"], []),
        "consistency": str(row["consistency_text"] or ""),
        "mediaCoverage": _safe_json(row["media_coverage_json"], []),
        "partners": _safe_json(row["partners_json"], []),
        "wordCloud": _safe_json(row["word_cloud_json"], []),
        "stakeholderPerceivability": _safe_json(
            row["stakeholder_perceivability_json"], []
        ),
        "strategyAlignmentScore": (
            int(row["strategy_alignment_score"])
            if row["strategy_alignment_score"] is not None
            else None
        ),
        "strategyAlignmentGrade": (
            _score_to_grade(int(row["strategy_alignment_score"]))
            if row["strategy_alignment_score"] is not None
            else None
        ),
        "isStale": (
            not stored_manifest
            or stored_manifest != current["manifestSha256"]
        ),
        "llmModel": str(row["llm_model"] or ""),
        "error": row["error"],
        "createdAt": str(row["created_at"] or ""),
    }


def _score_to_grade(score: int) -> str:
    if score >= 90:
        return "A+"
    if score >= 80:
        return "A"
    if score >= 70:
        return "A-"
    if score >= 60:
        return "B"
    if score >= 50:
        return "B-"
    if score >= 40:
        return "C"
    if score >= 30:
        return "C-"
    if score >= 20:
        return "D"
    if score >= 10:
        return "D-"
    return "F"


__all__ = [
    "BrandMirrorSnapshot",
    "latest_brand_mirror_snapshot",
    "run_brand_mirror_analysis",
]
