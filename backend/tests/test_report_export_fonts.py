from __future__ import annotations

import zipfile

from docx import Document
from docx.oxml.ns import qn

from app.services.report_chart_generator import _pick_cn_font
from app.services.report_docx_renderer import _libreoffice_font_environment
from app.services.report_docx_helpers import (
    preferred_docx_cjk_font,
    set_run_font,
)


def test_docx_cjk_font_is_platform_specific() -> None:
    assert preferred_docx_cjk_font("Darwin") == "Hiragino Sans GB"
    assert preferred_docx_cjk_font("Windows") == "Microsoft YaHei"
    assert preferred_docx_cjk_font("Linux") == "Noto Sans CJK SC"


def test_set_run_font_serializes_renderable_macos_cjk_font(tmp_path) -> None:
    document = Document()
    run = document.add_paragraph().add_run("数据库报告中文可读")
    set_run_font(run)
    output = tmp_path / "report-font.docx"
    document.save(output)

    with zipfile.ZipFile(output) as archive:
        document_xml = archive.read("word/document.xml").decode("utf-8")

    expected_font = preferred_docx_cjk_font()
    assert f'w:eastAsia="{expected_font}"' in document_xml
    assert 'w:eastAsia="微软雅黑"' not in document_xml
    assert run._element.get_or_add_rPr().find(qn("w:rFonts")) is not None


def test_chart_font_selection_uses_installed_cjk_before_dejavu() -> None:
    assert (
        _pick_cn_font({"Arial Unicode MS", "DejaVu Sans"})
        == "Arial Unicode MS"
    )
    assert (
        _pick_cn_font({"Hiragino Sans GB", "Arial Unicode MS", "DejaVu Sans"})
        == "Hiragino Sans GB"
    )
    assert _pick_cn_font({"DejaVu Sans"}) == "DejaVu Sans"


def test_libreoffice_uses_system_fontconfig_on_macos(tmp_path) -> None:
    fontconfig = tmp_path / "fonts.conf"
    fontconfig.write_text("<fontconfig/>", encoding="utf-8")

    environment = _libreoffice_font_environment(
        system_name="Darwin",
        base_environment={"PATH": "/usr/bin"},
        fontconfig_candidates=[fontconfig],
    )

    assert environment["PATH"] == "/usr/bin"
    assert environment["FONTCONFIG_FILE"] == str(fontconfig)


def test_libreoffice_preserves_explicit_fontconfig_and_other_platforms(
    tmp_path,
) -> None:
    candidate = tmp_path / "fonts.conf"
    candidate.write_text("<fontconfig/>", encoding="utf-8")

    explicit = _libreoffice_font_environment(
        system_name="Darwin",
        base_environment={"FONTCONFIG_FILE": "/custom/fonts.conf"},
        fontconfig_candidates=[candidate],
    )
    linux = _libreoffice_font_environment(
        system_name="Linux",
        base_environment={"PATH": "/usr/bin"},
        fontconfig_candidates=[candidate],
    )

    assert explicit["FONTCONFIG_FILE"] == "/custom/fonts.conf"
    assert "FONTCONFIG_FILE" not in linux
