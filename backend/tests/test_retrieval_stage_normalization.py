"""Regression tests for retrieval-stage normalization.

The bug this guards against: the user asks a question, evidence is collected
into EvidenceItems where ``retrievalStage`` is legally Optional (None allowed),
but the downstream KnowledgeSearchHitRecord declares ``stage`` as a strict
Literal of four values. Passing ``stage=item.retrievalStage`` straight through
used to blow up at runtime with::

    1 validation error for KnowledgeSearchHitRecord
    stage
      Input should be 'master_index', 'surrogate', 'raw_chunk' or 'state_pool'
      [type=literal_error, input_value=None, input_type=NoneType]

These tests lock in two layers of defence:

1. ``normalize_retrieval_stage`` — centralised white-list helper used by every
   call site that builds ``EvidenceItem.retrievalStage`` / ``KnowledgeSearch
   HitRecord.stage`` from upstream data.
2. ``KnowledgeSearchHitRecord`` field validator — coerces any
   None/legacy/unknown stage to ``"raw_chunk"`` so future call sites that
   forget to call the helper still produce a valid record.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.models import (
    EvidenceItem,
    KnowledgeSearchHitRecord,
    RETRIEVAL_STAGE_VALUES,
    normalize_retrieval_stage,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.data_center_search import (
    _authorized_citation_items,
    _citation_to_evidence_item,
    _to_evidence_item,
)
from app.services.evidence_identity_resolver import (
    EvidenceIdentity,
    EvidenceIdentityResolutionError,
)
from app.services.knowledge_v2 import CitationMatch


class TestNormalizeRetrievalStage:
    def test_valid_values_pass_through(self) -> None:
        for stage in RETRIEVAL_STAGE_VALUES:
            assert normalize_retrieval_stage(stage) == stage

    def test_none_defaults_to_raw_chunk(self) -> None:
        assert normalize_retrieval_stage(None) == "raw_chunk"

    def test_empty_string_defaults_to_raw_chunk(self) -> None:
        assert normalize_retrieval_stage("") == "raw_chunk"

    def test_unknown_value_defaults_to_raw_chunk(self) -> None:
        # "doc_index" / "section_index" are display aliases used elsewhere but
        # not part of the underlying Literal — they must fall back, not leak.
        assert normalize_retrieval_stage("doc_index") == "raw_chunk"
        assert normalize_retrieval_stage("unknown_stage") == "raw_chunk"

    def test_vector_chunk_alias_defaults_to_raw_chunk(self) -> None:
        assert normalize_retrieval_stage("vector_chunk") == "raw_chunk"

    def test_state_pool_is_not_downgraded(self) -> None:
        # Regression: the old dict.get pattern only listed master_index and
        # surrogate, so state_pool silently became raw_chunk. The helper must
        # preserve it.
        assert normalize_retrieval_stage("state_pool") == "state_pool"

    def test_custom_default(self) -> None:
        assert normalize_retrieval_stage(None, default="master_index") == "master_index"


class TestKnowledgeSearchHitRecordStageValidator:
    def _hit(self, **overrides: object) -> KnowledgeSearchHitRecord:
        kwargs: dict[str, object] = {
            "title": "t",
            "excerpt": "x",
            "score": 0.5,
            "stage": "raw_chunk",
        }
        kwargs.update(overrides)
        return KnowledgeSearchHitRecord(**kwargs)  # type: ignore[arg-type]

    def test_accepts_each_valid_stage(self) -> None:
        for stage in RETRIEVAL_STAGE_VALUES:
            assert self._hit(stage=stage).stage == stage

    def test_coerces_none_to_raw_chunk(self) -> None:
        # Before fix this raised: literal_error for stage=None.
        assert self._hit(stage=None).stage == "raw_chunk"

    def test_coerces_unknown_string_to_raw_chunk(self) -> None:
        assert self._hit(stage="something_else").stage == "raw_chunk"

    def test_coerces_empty_string_to_raw_chunk(self) -> None:
        assert self._hit(stage="").stage == "raw_chunk"


class TestEvidenceItemRetrievalStageRemainsOptional:
    """EvidenceItem.retrievalStage stays Optional; only the downstream
    KnowledgeSearchHitRecord coerces. EvidenceItem is the source-of-truth
    record so we keep its semantics permissive."""

    def _evidence(self, **overrides: object) -> EvidenceItem:
        kwargs: dict[str, object] = {
            "id": "ev_1",
            "title": "t",
            "excerpt": "x",
            "sourceType": "knowledge_chunk",
        }
        kwargs.update(overrides)
        return EvidenceItem(**kwargs)  # type: ignore[arg-type]

    def test_none_retrieval_stage_is_kept(self) -> None:
        item = self._evidence(retrievalStage=None)
        assert item.retrievalStage is None

    def test_valid_state_pool_is_preserved(self) -> None:
        item = self._evidence(retrievalStage="state_pool")
        assert item.retrievalStage == "state_pool"

    def test_hit_constructed_from_evidence_with_none_stage_does_not_raise(self) -> None:
        # End-to-end regression for the original incident — building a hit
        # straight from an EvidenceItem whose retrievalStage is None must now
        # succeed (validator coerces to raw_chunk) instead of raising.
        evidence = self._evidence(retrievalStage=None)
        hit = KnowledgeSearchHitRecord(
            title=evidence.title,
            excerpt=evidence.excerpt,
            score=0.0,
            stage=evidence.retrievalStage,  # type: ignore[arg-type]
        )
        assert hit.stage == "raw_chunk"


class TestDataCenterEvidenceAdapters:
    def test_dictionary_vector_chunk_is_normalized_before_evidence_validation(self) -> None:
        item = _to_evidence_item(
            1,
            {"title": "向量命中", "excerpt": "命中正文", "sourceStage": "vector_chunk"},
            prefix="vector",
            source_type="knowledge_chunk",
            stage="raw_chunk",
        )
        assert item.retrievalStage == "raw_chunk"

    def test_ordinary_library_search_excludes_unanchored_sibling_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        citations = [
            CitationMatch(
                knowledge_document_id="kd_valid",
                chunk_id="chunk_valid",
                title="有效原文",
                excerpt="有效正文",
                score=1.0,
                coverage=1.0,
                section_label="第 3 页",
                source_stage="raw_chunk",
                drillthrough_used=True,
                matched_terms=["有效"],
                path=None,
            ),
            CitationMatch(
                knowledge_document_id="",
                chunk_id=None,
                title="事件线注释",
                excerpt="没有文档分块锚点",
                score=0.5,
                coverage=0.5,
                section_label="关键活动",
                source_stage="state_pool",
                drillthrough_used=False,
                matched_terms=[],
                path=None,
            ),
        ]

        def resolve(
            _db: object,
            *,
            item: CitationMatch,
            index: int,
            **_kwargs: object,
        ) -> EvidenceItem:
            if not item.chunk_id:
                raise EvidenceIdentityResolutionError("evidence_identity_anchor_missing")
            return EvidenceItem(
                id=f"bundle_{index}",
                title=item.title,
                excerpt=item.excerpt,
                sourceType="knowledge_chunk",
                documentId="doc_valid",
                knowledgeDocumentId="kd_valid",
                v2DocumentId="v2_valid",
                chunkId="chunk_valid",
                retrievalStage="raw_chunk",
            )

        monkeypatch.setattr(
            "app.services.data_center_search._citation_to_evidence_item",
            resolve,
        )
        items, reasons = _authorized_citation_items(
            object(),  # type: ignore[arg-type]
            client_id="client_1",
            access_context=DataCenterAccessContext(viewer_user_id="user_1"),
            citations=citations,
            strict_boundary=False,
        )

        assert [item.documentId for item in items] == ["doc_valid"]
        assert reasons == ["evidence_identity_anchor_missing"]

        strict_items, strict_reasons = _authorized_citation_items(
            object(),  # type: ignore[arg-type]
            client_id="client_1",
            access_context=DataCenterAccessContext(viewer_user_id="user_1"),
            citations=citations,
            strict_boundary=True,
            required_document_ids=frozenset({"doc_valid"}),
        )
        assert [item.documentId for item in strict_items] == ["doc_valid"]
        assert strict_reasons == ["evidence_identity_anchor_missing"]

        with pytest.raises(
            EvidenceIdentityResolutionError,
            match="evidence_identity_anchor_missing",
        ):
            _authorized_citation_items(
                object(),  # type: ignore[arg-type]
                client_id="client_1",
                access_context=DataCenterAccessContext(viewer_user_id="user_1"),
                citations=citations,
                strict_boundary=True,
                required_document_ids=frozenset({"doc_missing"}),
            )

    def test_citation_vector_chunk_is_normalized_before_evidence_validation(
        self, monkeypatch
    ) -> None:
        citation = CitationMatch(
            knowledge_document_id="kd_1",
            chunk_id="chunk_1",
            title="向量命中",
            excerpt="命中正文",
            score=1.0,
            coverage=1.0,
            section_label="正文",
            source_stage="vector_chunk",
            drillthrough_used=True,
            matched_terms=["命中"],
            path=None,
        )
        monkeypatch.setattr(
            "app.services.data_center_search.resolve_active_evidence_identity",
            lambda *args, **kwargs: EvidenceIdentity(
                document_id="doc_1",
                knowledge_document_id="kd_1",
                v2_document_id="v2_1",
                chunk_id="chunk_1",
            ),
        )
        item = _citation_to_evidence_item(
            object(),  # type: ignore[arg-type]
            client_id="client_1",
            access_context=DataCenterAccessContext(
                sandbox_id="sandbox_1",
                organization_id="",
                viewer_user_id="user_1",
            ),
            index=1,
            item=citation,
        )
        assert item.retrievalStage == "raw_chunk"
