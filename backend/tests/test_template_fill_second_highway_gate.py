from __future__ import annotations

from pathlib import Path


MAIN_SOURCE = Path(__file__).resolve().parents[1] / "app" / "main.py"


def _function_region(start: str, end: str) -> str:
    source = MAIN_SOURCE.read_text(encoding="utf-8")
    return source[source.index(start) : source.index(end, source.index(start))]


def test_template_context_has_one_frozen_workspace_and_no_client_only_second_highway() -> None:
    region = _function_region(
        "    def build_template_fill_context(",
        "    def summarize_template_field_basis(",
    )

    assert "workspace_context: WorkspaceContext" in region
    assert "access_context: DataCenterAccessContext" in region
    assert "build_retrieval_bundle(" in region
    assert "access_context=access_context" in region
    assert "build_client_summary(client_id, workspace_context=workspace_context)" in region
    assert "_visible_event_line_rows_for_client(" in region
    assert "workspace_context," in region
    assert "eligible_shared_document_reference_ids(" in region
    assert "shared_reference_ids" in region

    for forbidden in (
        "FROM v2_documents",
        "FROM client_narrative_local_mirror",
        "FROM judgment_versions",
        "FROM contract_structures",
        "FROM atomic_facts",
        "FROM file_identities",
        "FROM historical_reference_links",
        "FROM data_gaps",
        "collect_template_fill_public_hints",
        "_active_workspace_context_snapshot()",
        "workspace_for_client(",
        "build_dna_tool_context_from_workspace(",
    ):
        assert forbidden not in region


def test_sync_and_background_template_fill_keep_the_entry_workspace_snapshot() -> None:
    region = _function_region(
        "    def _fill_client_template_docx_impl(",
        "    def workspace_for_client(",
    )

    assert "workspace_context: WorkspaceContext" in region
    assert "build_client_summary(client_id, workspace_context=workspace_context)" in region
    assert "workspace_context,\n                access_context" in region
    assert "_active_workspace_context_snapshot()" not in region
    assert "allow_web_supplement = False" in region


def test_template_fill_run_updates_are_sparse_before_terminal_cas() -> None:
    region = _function_region(
        "    def update_client_template_fill_run(",
        "    def build_client_template_fill_run(",
    )

    assert "SELECT * FROM client_template_fill_runs" not in region
    assert 'updates: dict[str, object] = {"updated_at": now_iso()}' in region
    assert 'if progress is not None:' in region
    assert 'if clear_results:' in region
    assert 'if clear_current_field_label:' in region
    assert 'if clear_output_path:' in region
    assert "row[" not in region
    assert "cas_update_template_fill_run(" in region
