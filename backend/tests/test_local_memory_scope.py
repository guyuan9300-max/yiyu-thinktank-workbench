from __future__ import annotations

import json
import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.local_memory import gather_project_context_for_ai


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_ai_memory_reader_never_scans_unrequested_clients_or_legacy_cache(tmp_path: Path) -> None:
    root = tmp_path / "memory"
    _write(root / "org_memory.md", "SECRET-ORG")
    _write(root / "projects" / "client-a" / "project_memory.md", "VISIBLE-CLIENT-A")
    _write(root / "projects" / "client-a" / "event_lines" / "event-a.md", "VISIBLE-EVENT-A")
    _write(root / "projects" / "client-a" / "event_lines" / "event-a2.md", "HIDDEN-EVENT-A2")
    _write(root / "projects" / "client-b" / "project_memory.md", "SECRET-CLIENT-B")
    _write(root / "projects" / "general" / "project_memory.md", "SECRET-GENERAL")
    legacy_cache = tmp_path / "Cache" / "event-line-attachments" / "leak.text.json"
    _write(legacy_cache, json.dumps({"title": "跨范围附件", "text": "SECRET-ATTACHMENT" * 20}))

    context = gather_project_context_for_ai(
        tmp_path,
        client_ids=["client-a"],
        event_line_ids=["event-a"],
    )

    assert "VISIBLE-CLIENT-A" in context
    assert "VISIBLE-EVENT-A" in context
    for forbidden in (
        "SECRET-ORG",
        "HIDDEN-EVENT-A2",
        "SECRET-CLIENT-B",
        "SECRET-GENERAL",
        "SECRET-ATTACHMENT",
    ):
        assert forbidden not in context


def test_empty_client_scope_returns_no_memory(tmp_path: Path) -> None:
    _write(tmp_path / "memory" / "projects" / "client-a" / "project_memory.md", "SECRET")

    assert gather_project_context_for_ai(tmp_path, client_ids=[]) == ""


def test_explicit_empty_event_line_scope_does_not_expand_to_all_events(tmp_path: Path) -> None:
    root = tmp_path / "memory" / "projects" / "client-a"
    _write(root / "project_memory.md", "VISIBLE-CLIENT")
    _write(root / "event_lines" / "event-a.md", "HIDDEN-EVENT")

    context = gather_project_context_for_ai(
        tmp_path,
        client_ids=["client-a"],
        event_line_ids=[],
    )

    assert "VISIBLE-CLIENT" in context
    assert "HIDDEN-EVENT" not in context
