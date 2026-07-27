from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.models import (
    DataCenterRequestRecord,
    DataCenterScopeRecord,
    PageContextPackRecord,
    RetrievalModelSettingsRecord,
    RouteDecisionRecord,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services import data_center_kernel as data_center_kernel_module
from app.services import data_center_search as data_center_search_module
from app.services.data_center_kernel import resolve_data_center_kernel
from app.services.data_center_proposal import ensure_data_center_proposal_draft_schema
from app.services.data_center_search import build_data_center_retrieval_items
from app.services.data_center_shadow import ensure_data_center_shadow_schema
from app.services.evidence_quality_store import ensure_evidence_quality_annotation_schema
from app.services.grounded_answer_truth import (
    _CatalogDocument,
    StrictSourceScope,
    is_strict_original_file_prompt,
    requested_source_filenames,
    resolve_strict_source_scope,
    strict_source_failure_reason,
)
from app.services.workspace_answer_safety import resolve_workspace_answer_usability
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID


def _access_context(*, organization_id: str = "") -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id=organization_id,
        viewer_user_id="test_local_operator",
        role="admin",
    )


def _seed_client(db: Database, client_id: str = "client_1") -> None:
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES(?, ?, '测试客户', '测试客户', '公益', '陪伴', '', '推进中',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (client_id, DEFAULT_LOCAL_SANDBOX_ID),
    )


def _seed_raw_document(
    db: Database,
    *,
    tmp_path: Path,
    document_id: str,
    filename: str,
    content: str,
    folder: str = "",
    parse_status: str = "ready",
    is_searchable: bool = True,
    document_is_searchable: bool | None = None,
    v2_is_searchable: bool | None = None,
    document_lifecycle_status: str = "active",
    v2_lifecycle_status: str = "active",
) -> None:
    source_dir = tmp_path / folder
    source_dir.mkdir(parents=True, exist_ok=True)
    source_path = source_dir / filename
    source_path.write_text(content, encoding="utf-8")
    v2_id = f"v2_{document_id}"
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source, excerpt,
            tags_json, created_at, document_family_id, canonical_kind, origin_id
        ) VALUES(?, 'client_1', ?, ?, ?, 'txt', 'file_import', ?, '[]',
                 '2026-07-19T00:00:00', ?, 'raw_file', ?)
        """,
        (document_id, filename, str(source_path), str(source_path), content[:80], f"family_{document_id}", document_id),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            material_layer, visible_category, secondary_category, parse_status,
            preview_text, doc_index_text, content_hash, markdown_content,
            classification_confidence, section_count, chunk_count, imported_at, updated_at,
            document_family_id, canonical_kind, origin_id
        ) VALUES(?, 'client_1', ?, ?, ?, ?, 'txt', 'evidence', '项目资料', '测试资料',
                 'ready', ?, ?, ?, ?, 1.0, 1, 1,
                 '2026-07-19T00:00:00', '2026-07-19T00:00:00', ?, 'raw_file', ?)
        """,
        (
            v2_id,
            document_id,
            str(source_path),
            str(source_path),
            filename,
            content[:80],
            filename,
            f"hash_{document_id}",
            content,
            f"family_{document_id}",
            document_id,
        ),
    )
    db.execute(
        "UPDATE documents SET is_searchable = ?, lifecycle_status = ? WHERE id = ?",
        (
            1 if (is_searchable if document_is_searchable is None else document_is_searchable) else 0,
            document_lifecycle_status,
            document_id,
        ),
    )
    db.execute(
        "UPDATE v2_documents SET parse_status = ?, is_searchable = ?, lifecycle_status = ? WHERE id = ?",
        (
            parse_status,
            1 if (is_searchable if v2_is_searchable is None else v2_is_searchable) else 0,
            v2_lifecycle_status,
            v2_id,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_sections(id, v2_document_id, section_index, title, content, searchable_text, char_count, created_at)
        VALUES(?, ?, 0, '正文', ?, ?, ?, '2026-07-19T00:00:00')
        """,
        (f"section_{document_id}", v2_id, content, content, len(content)),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(id, v2_document_id, v2_section_id, chunk_index, section_label,
                              content, searchable_text, char_count, created_at)
        VALUES(?, ?, ?, 0, '正文', ?, ?, ?, '2026-07-19T00:00:00')
        """,
        (f"chunk_{document_id}", v2_id, f"section_{document_id}", content, content, len(content)),
    )


def _workspace_inputs(client_id: str = "client_1") -> tuple[PageContextPackRecord, RouteDecisionRecord]:
    return (
        PageContextPackRecord(page="workspace_chat", scopeType="client", scopeId=client_id, clientId=client_id),
        RouteDecisionRecord(
            intent="general",
            retrievalMode="hybrid",
            dataSources=["raw_docs"],
            shouldUseRawEvidence=True,
        ),
    )


def test_filename_parser_handles_chinese_quotes_spaces_paths_and_multiple_files_once() -> None:
    prompt = (
        "请只根据《/old/Alpha File.TXT》、『Beta File.pdf』、（Gamma File.docx）、"
        "`Delta File.md`和 C:\\docs\\Epsilon File.pptx 回答"
    )

    assert requested_source_filenames(prompt) == (
        "Alpha File.TXT",
        "Beta File.pdf",
        "Gamma File.docx",
        "Delta File.md",
        "Epsilon File.pptx",
    )
    assert requested_source_filenames('请只根据“weekly review.txt”回答') == ("weekly review.txt",)
    assert requested_source_filenames("请只根据a.txt和b.txt回答") == ("a.txt", "b.txt")


def test_generic_material_word_is_not_misclassified_as_an_exact_file_boundary() -> None:
    prompt = "资料里出现了哪两个金额语境？"

    assert requested_source_filenames(prompt) == ()
    assert is_strict_original_file_prompt(prompt) is False


def test_full_catalog_duplicate_basename_is_ambiguous_even_if_retrieval_could_hit_one(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_a", filename="shared.txt", content="萤火虫计划已进入第二阶段", folder="a")
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_b", filename="shared.txt", content="海豚计划仍在第一阶段", folder="b")

    scope = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 shared.txt 说明萤火虫计划",
        access_context=_access_context(),
    )

    assert scope.status == "ambiguous"
    assert scope.document_ids == frozenset()
    assert strict_source_failure_reason(scope.status) == "strict_source_ambiguous"


def test_working_document_stable_id_disambiguates_same_basename_and_mismatch_fails_closed(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_a", filename="shared.txt", content="甲资料", folder="a")
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_b", filename="shared.txt", content="乙资料", folder="b")
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_c", filename="other.txt", content="丙资料", folder="c")

    resolved = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 shared.txt 回答",
        working_document_ids=["doc_a"],
        access_context=_access_context(),
    )
    mismatch = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 shared.txt 回答",
        working_document_ids=["doc_c"],
        access_context=_access_context(),
    )

    assert resolved.status == "resolved"
    assert resolved.document_ids == frozenset({"doc_a"})
    assert mismatch.status == "working_document_mismatch"
    assert mismatch.document_ids == frozenset()


def test_only_ready_searchable_documents_participate_in_strict_filename_resolution(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_ready",
        filename="shared.txt",
        content="当前可用资料",
        folder="ready",
    )
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_queued",
        filename="shared.txt",
        content="仍在排队",
        folder="queued",
        parse_status="queued",
    )
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_processing",
        filename="shared.txt",
        content="仍在处理",
        folder="processing",
        parse_status="processing",
    )
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_hidden",
        filename="shared.txt",
        content="明确不可检索",
        folder="hidden",
        is_searchable=False,
    )

    resolved = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 shared.txt 回答",
        access_context=_access_context(),
    )
    queued_mismatch = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 shared.txt 回答",
        working_document_ids=["doc_queued"],
        access_context=_access_context(),
    )

    assert resolved.status == "resolved"
    assert resolved.document_ids == frozenset({"doc_ready"})
    assert queued_mismatch.status == "working_document_mismatch"


def test_conflicting_document_and_v2_eligibility_states_fail_closed(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    cases = (
        ("doc_document_hidden", "document-hidden.txt", {"document_is_searchable": False}),
        ("doc_v2_hidden", "v2-hidden.txt", {"v2_is_searchable": False}),
        ("doc_document_superseded", "document-superseded.txt", {"document_lifecycle_status": "superseded"}),
        ("doc_v2_superseded", "v2-superseded.txt", {"v2_lifecycle_status": "superseded"}),
    )
    for document_id, filename, state in cases:
        _seed_raw_document(
            db,
            tmp_path=tmp_path,
            document_id=document_id,
            filename=filename,
            content=f"{filename} 不应进入严格检索目录",
            folder=document_id,
            **state,
        )

    for _, filename, _ in cases:
        scope = resolve_strict_source_scope(
            db,
            client_id="client_1",
            prompt=f"请只根据 {filename} 回答",
            access_context=_access_context(),
        )
        assert scope.status == "not_found"
        assert scope.document_ids == frozenset()


def test_superseded_knowledge_document_does_not_create_false_ambiguity(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_current",
        filename="shared.txt",
        content="当前版本",
        folder="current",
    )
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_superseded",
        filename="shared.txt",
        content="已被替代版本",
        folder="superseded",
    )
    for document_id, lifecycle_status in (
        ("doc_current", "current"),
        ("doc_superseded", "superseded"),
    ):
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, document_id, doc_uid, original_path, kind,
                primary_category, secondary_category, binary_hash, normalized_hash,
                created_at, updated_at, lifecycle_status
            ) VALUES(?, 'client_1', ?, ?, ?, 'txt', '项目资料', '测试资料', ?, ?,
                     '2026-07-19T00:00:00', '2026-07-19T00:00:00', ?)
            """,
            (
                f"kd_{document_id}",
                document_id,
                f"uid_{document_id}",
                f"/{document_id}/shared.txt",
                f"binary_{document_id}",
                f"normalized_{document_id}",
                lifecycle_status,
            ),
        )

    scope = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 shared.txt 回答",
        access_context=_access_context(),
    )

    assert scope.status == "resolved"
    assert scope.document_ids == frozenset({"doc_current"})


def test_strict_imported_file_without_name_uses_only_valid_working_ids(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_a", filename="alpha.txt", content="甲资料")

    resolved = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据已导入的文件回答",
        working_document_ids=["doc_a"],
        access_context=_access_context(),
    )
    missing = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据已导入的文件回答",
        access_context=_access_context(),
    )
    mismatch = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据已导入的文件回答",
        working_document_ids=["doc_other_client_or_stale"],
        access_context=_access_context(),
    )

    assert resolved.status == "resolved"
    assert resolved.document_ids == frozenset({"doc_a"})
    assert missing.status == "scope_missing"
    assert mismatch.status == "working_document_mismatch"


def test_missing_stable_id_has_its_own_failure_reason(monkeypatch, tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    monkeypatch.setattr(
        "app.services.grounded_answer_truth._authoritative_raw_document_catalog",
        lambda *args, **kwargs: [_CatalogDocument(document_id="", filenames=frozenset({"orphan.txt"}))],
    )

    scope = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 orphan.txt 回答",
        access_context=_access_context(),
    )

    assert scope.status == "missing_stable_id"
    assert strict_source_failure_reason(scope.status) == "strict_source_missing_stable_id"


def test_pre_retrieval_scope_is_an_explicit_hard_allowlist_and_empty_never_falls_back(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_alpha", filename="alpha.txt", content="萤火虫计划已进入第二阶段", folder="a")
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_beta", filename="beta.txt", content="海豚计划仍在第一阶段", folder="b")
    page_context, route = _workspace_inputs()

    items, _, scope = build_data_center_retrieval_items(
        db,
        data_dir=tmp_path,
        client_id="client_1",
        prompt="请只根据 alpha.txt 说明项目进度",
        page_context=page_context,
        route_decision=route,
        settings=RetrievalModelSettingsRecord(),
        access_context=_access_context(),
    )
    assert scope.status == "resolved"
    assert scope.document_ids == frozenset({"doc_alpha"})
    assert {item.documentId for item in items} <= {"doc_alpha"}

    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_same_a", filename="shared.txt", content="萤火虫独有内容", folder="same_a")
    _seed_raw_document(db, tmp_path=tmp_path, document_id="doc_same_b", filename="shared.txt", content="海豚独有内容", folder="same_b")
    ambiguous_items, _, ambiguous_scope = build_data_center_retrieval_items(
        db,
        data_dir=tmp_path,
        client_id="client_1",
        prompt="请只根据 shared.txt 说明萤火虫内容",
        page_context=page_context,
        route_decision=route,
        settings=RetrievalModelSettingsRecord(),
        access_context=_access_context(),
    )
    assert ambiguous_scope.status == "ambiguous"
    assert ambiguous_items == []


def test_new_scope_failure_reasons_are_fail_closed_for_public_and_derivative_use() -> None:
    for reason in (
        "strict_source_scope_missing",
        "strict_source_not_found",
        "strict_source_ambiguous",
        "strict_source_missing_stable_id",
        "strict_source_working_document_mismatch",
        "strict_source_review_unavailable",
    ):
        usability = resolve_workspace_answer_usability(
            role="assistant",
            status="success",
            answer_mode="grounded_fallback",
            failure_reason=reason,
        )
        assert usability.quality_status == "rejected"
        assert usability.usable_for_display is False
        assert usability.usable_for_derivative is False


def test_explicit_strict_mode_without_any_source_fails_as_scope_missing(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)

    strict = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请回答这个问题",
        source_scope_mode="strict",
        access_context=_access_context(),
    )
    augment = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请回答这个问题",
        working_document_ids=["doc_a"],
        source_scope_mode="augment",
        access_context=_access_context(),
    )

    assert strict.status == "scope_missing"
    assert strict_source_failure_reason(strict.status) == "strict_source_scope_missing"
    assert augment.status == "not_applicable"


def test_kernel_strict_preflight_failure_reads_no_context_invokes_no_ai_and_writes_no_derivatives(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    ensure_data_center_proposal_draft_schema(db)
    ensure_data_center_shadow_schema(db)
    ensure_evidence_quality_annotation_schema(db)
    tracked_tables = (
        "data_center_proposal_drafts",
        "data_center_shadow_runs",
        "evidence_quality_annotations",
    )
    before = {
        table: int(db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
        for table in tracked_tables
    }

    class ExplodingAi:
        def __getattr__(self, name: str):
            raise AssertionError(f"strict preflight failure must not call AI service: {name}")

    for mode in ("answer", "search", "prep", "proposal", "diagnostic"):
        result = resolve_data_center_kernel(
            db,
            data_dir=tmp_path,
            request=DataCenterRequestRecord(
                scope=DataCenterScopeRecord(
                    page="workspace_chat",
                    scopeType="client",
                    scopeId="client_1",
                    clientId="client_1",
                ),
                prompt="请只根据 not_exists_omega.txt 回答",
                mode=mode,
                sourceScopeMode="strict",
                includeRawEvidence=True,
                includeActionSuggestions=True,
                shadow=True,
                persistDrafts=True,
                persistQuality=True,
            ),
            trusted_access_context=_access_context(),
            ai_service=ExplodingAi(),
        )

        assert result.debug["safeFailure"] is True
        assert result.debug["failureReason"] == "strict_source_not_found"
        assert result.pageContext is not None
        assert result.pageContext.rawEvidence == []
        assert result.pageContext.officialJudgments == []
        assert result.answerMaterial is None
        assert result.answerPlan is None
        assert result.searchResult is None
        assert result.prepResult is None
        assert result.proposalDrafts == []
        assert result.actionSuggestions == []

    after = {
        table: int(db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
        for table in tracked_tables
    }
    assert after == before


def test_kernel_strict_scope_revoked_between_preflight_and_retrieval_fails_without_derivative_writes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_revoked",
        filename="revoked.txt",
        content="不应在范围撤销后进入回答链",
    )
    ensure_data_center_proposal_draft_schema(db)
    ensure_data_center_shadow_schema(db)
    ensure_evidence_quality_annotation_schema(db)
    tracked_tables = (
        "data_center_proposal_drafts",
        "data_center_shadow_runs",
        "evidence_quality_annotations",
    )
    before = {table: int(db.scalar(f"SELECT COUNT(*) FROM {table}") or 0) for table in tracked_tables}
    resolved = StrictSourceScope(("revoked.txt",), (), frozenset({"doc_revoked"}), "resolved")
    revoked = StrictSourceScope(("revoked.txt",), (), frozenset(), "not_found")

    monkeypatch.setattr(data_center_kernel_module, "resolve_strict_source_scope", lambda *args, **kwargs: resolved)
    monkeypatch.setattr(data_center_search_module, "resolve_strict_source_scope", lambda *args, **kwargs: revoked)

    result = resolve_data_center_kernel(
        db,
        data_dir=tmp_path,
        request=DataCenterRequestRecord(
            scope=DataCenterScopeRecord(
                page="workspace_chat",
                scopeType="client",
                scopeId="client_1",
                clientId="client_1",
            ),
            prompt="请只根据 revoked.txt 回答",
            mode="proposal",
            includeRawEvidence=True,
            includeActionSuggestions=True,
            sourceScopeMode="strict",
            shadow=True,
            persistDrafts=True,
            persistQuality=True,
        ),
        trusted_access_context=_access_context(),
        ai_service=None,
    )

    assert result.debug["safeFailure"] is True
    assert result.debug["failureReason"] == "retrieval_scope_document_not_authorized"
    assert result.answerMaterial is None
    assert result.proposalDrafts == []
    assert result.actionSuggestions == []
    after = {table: int(db.scalar(f"SELECT COUNT(*) FROM {table}") or 0) for table in tracked_tables}
    assert after == before


def test_strict_catalog_uses_trusted_organization_scope_before_filename_resolution(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_client(db)
    _seed_raw_document(
        db,
        tmp_path=tmp_path,
        document_id="doc_org_b",
        filename="org_b_secret.txt",
        content="仅属于组织 B 的预算信息",
    )
    db.execute("UPDATE documents SET organization_id = 'org_b' WHERE id = 'doc_org_b'")
    db.execute("UPDATE v2_documents SET organization_id = 'org_b' WHERE document_id = 'doc_org_b'")

    denied = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 org_b_secret.txt 回答",
        source_scope_mode="strict",
        access_context=_access_context(organization_id="org_a"),
    )
    allowed = resolve_strict_source_scope(
        db,
        client_id="client_1",
        prompt="请只根据 org_b_secret.txt 回答",
        source_scope_mode="strict",
        access_context=_access_context(organization_id="org_b"),
    )

    assert denied.status == "not_found"
    assert denied.document_ids == frozenset()
    assert allowed.status == "resolved"
    assert allowed.document_ids == frozenset({"doc_org_b"})
