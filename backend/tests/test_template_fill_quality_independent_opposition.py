from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.db import Database
from app.services.ai import AiHealth, AiService


def _service(tmp_path: Path) -> AiService:
    return AiService(Database(tmp_path / "template-opposition.db"), {"qwen": SimpleNamespace()})


def test_precise_fact_rejects_dazhi_estimate_but_keeps_direct_fact(tmp_path: Path) -> None:
    service = _service(tmp_path)

    rejected = service._clean_template_field_value(
        "该机构登记日期大致为2021年5月。",
        field_type="precise_fact",
    )
    accepted = service._clean_template_field_value(
        "统一社会信用代码：53110000500000000X",
        field_type="precise_fact",
    )

    assert rejected.startswith("【待确认】")
    assert accepted == "统一社会信用代码：53110000500000000X"


def test_quantitative_result_rejects_unrelated_year_digit(tmp_path: Path) -> None:
    service = _service(tmp_path)

    rejected = service._clean_template_field_value(
        "截至2026年，近三年活动较多，覆盖面较广。",
        field_type="quantitative_result",
    )
    accepted = service._clean_template_field_value(
        "2024年共开展12场活动，服务430人次。",
        field_type="quantitative_result",
    )

    assert rejected.startswith("【待确认】")
    assert accepted == "2024年共开展12场活动，服务430人次。"


def test_governance_result_rejects_generic_slogan_without_mechanism(tmp_path: Path) -> None:
    service = _service(tmp_path)

    rejected = service._clean_template_field_value(
        "通过党建引领业务发展，强化部门协同联动。",
        field_type="governance_mechanism",
    )
    accepted = service._clean_template_field_value(
        "章程规定由理事会每季度审议项目计划，并由监事复核会议纪要。",
        field_type="governance_mechanism",
    )

    assert rejected.startswith("【待确认】")
    assert accepted == "章程规定由理事会每季度审议项目计划，并由监事复核会议纪要。"


def test_unavailable_model_never_promotes_context_header_to_filled_value(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        service,
        "get_health",
        lambda **_: AiHealth(
            provider="openai_compatible",
            provider_label="测试模型",
            base_url="https://model.example.test",
            model="model-test",
            ready=False,
            detail="credential unavailable",
            credential_source="unavailable",
            fingerprint=None,
        ),
    )

    value = service.generate_template_field_value(
        field_label="统一社会信用代码",
        template_name="年度模板.docx",
        client_name="示例仁慈基金会",
        context_summary="当前客户：示例仁慈基金会\n统一社会信用代码需要核验",
        field_type="precise_fact",
    )

    assert value.startswith("【待确认】")
    assert "模型服务" in value
    assert value != "当前客户：示例仁慈基金会"
