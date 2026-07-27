from pathlib import Path

from app.services import knowledge_v2


def test_pdf_uses_local_tesseract_after_native_and_ai_are_empty(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-test")
    monkeypatch.setattr(knowledge_v2, "_read_pdf_text", lambda _path: ("", []))
    monkeypatch.setattr(
        knowledge_v2,
        "_read_pdf_markdown_with_ai_ocr",
        lambda *_args, **_kwargs: (
            "",
            [],
            knowledge_v2.ExtractionMetadata(
                parse_status="failed",
                parse_error="未能解析出可用正文",
                failure_type="empty_pdf",
            ),
        ),
    )
    monkeypatch.setattr(
        knowledge_v2,
        "_read_pdf_markdown_with_local_tesseract",
        lambda *_args, **_kwargs: (
            "## 第 1 页\n\n示例公益机构扫描资料正文",
            [{"title": "第 1 页", "text": "示例公益机构扫描资料正文"}],
            knowledge_v2.ExtractionMetadata(parse_status="ready"),
        ),
    )

    extracted = knowledge_v2.extract_document_with_metadata(source)

    assert extracted.metadata.parse_status == "ready"
    assert extracted.sections == [
        {"title": "第 1 页", "text": "示例公益机构扫描资料正文"}
    ]
    assert "示例公益机构" in extracted.text


def test_local_tesseract_fallback_is_fail_closed_when_disabled(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-test")
    monkeypatch.setenv("YIYU_DISABLE_LOCAL_TESSERACT_OCR", "1")
    monkeypatch.setattr(knowledge_v2, "_pdf_page_count", lambda _path: 1)

    text, sections, metadata = (
        knowledge_v2._read_pdf_markdown_with_local_tesseract(source)
    )

    assert text == ""
    assert sections == []
    assert metadata.parse_status == "failed"
    assert metadata.failure_type == "empty_pdf"


def test_bulk_pdf_import_can_disable_expensive_quality_retry(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-test")
    observed: dict[str, object] = {}
    monkeypatch.setenv("YIYU_DISABLE_EXPENSIVE_OCR_QUALITY_RETRY", "1")
    monkeypatch.setattr(knowledge_v2, "_read_pdf_text", lambda _path: ("", []))

    def fake_ai_ocr(*_args, **kwargs):
        observed.update(kwargs)
        return (
            "## 第 1 页\n\n批量导入正文",
            [{"title": "第 1 页", "text": "批量导入正文"}],
            knowledge_v2.ExtractionMetadata(parse_status="ready"),
        )

    monkeypatch.setattr(
        knowledge_v2,
        "_read_pdf_markdown_with_ai_ocr",
        fake_ai_ocr,
    )

    extracted = knowledge_v2.extract_document_with_metadata(source)

    assert extracted.metadata.parse_status == "ready"
    assert observed["enable_quality_retry"] is False
