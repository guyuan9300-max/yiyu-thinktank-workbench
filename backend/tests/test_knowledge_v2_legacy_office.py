from __future__ import annotations

import subprocess
from pathlib import Path

from docx import Document as WordDocument
from pptx import Presentation

from app.services import knowledge_v2


def test_legacy_doc_fails_closed_when_converter_is_unavailable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "旧文档.doc"
    source.write_bytes(b"real binary content would be here")
    monkeypatch.setattr(knowledge_v2.shutil, "which", lambda _name: None)

    extracted = knowledge_v2.extract_document_with_metadata(source)

    assert extracted.text == ""
    assert extracted.metadata.parse_status == "failed"
    assert extracted.metadata.failure_type == "legacy_office_converter_unavailable"


def test_legacy_doc_is_converted_then_parsed_without_renaming_bytes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "旧文档.doc"
    original_bytes = b"OLE-DOC-AUTHORITY"
    source.write_bytes(original_bytes)
    monkeypatch.setattr(knowledge_v2.shutil, "which", lambda _name: "/fake/soffice")

    def fake_run(command, **_kwargs):  # type: ignore[no-untyped-def]
        output = Path(command[command.index("--outdir") + 1]) / "旧文档.docx"
        document = WordDocument()
        document.add_paragraph("旧版 DOC 唯一事实：项目代号 LEGACY-DOC-20260727。")
        document.save(output)
        return subprocess.CompletedProcess(command, 0, stdout="converted")

    monkeypatch.setattr(knowledge_v2.subprocess, "run", fake_run)
    extracted = knowledge_v2.extract_document_with_metadata(source)

    assert extracted.metadata.parse_status == "ready"
    assert "LEGACY-DOC-20260727" in extracted.text
    assert source.read_bytes() == original_bytes


def test_legacy_ppt_is_converted_then_keeps_slide_boundaries(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "旧演示.ppt"
    original_bytes = b"OLE-PPT-AUTHORITY"
    source.write_bytes(original_bytes)
    monkeypatch.setattr(knowledge_v2.shutil, "which", lambda _name: "/fake/soffice")

    def fake_run(command, **_kwargs):  # type: ignore[no-untyped-def]
        output = Path(command[command.index("--outdir") + 1]) / "旧演示.pptx"
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = "旧版 PPT 验证"
        slide.placeholders[1].text = "唯一事实 LEGACY-PPT-20260727"
        presentation.save(output)
        return subprocess.CompletedProcess(command, 0, stdout="converted")

    monkeypatch.setattr(knowledge_v2.subprocess, "run", fake_run)
    extracted = knowledge_v2.extract_document_with_metadata(source)

    assert extracted.metadata.parse_status == "ready"
    assert "LEGACY-PPT-20260727" in extracted.text
    assert any(section["title"].startswith("Slide 1") for section in extracted.sections)
    assert source.read_bytes() == original_bytes
