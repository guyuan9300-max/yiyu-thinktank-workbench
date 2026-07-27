from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services.workspace_query_router import route_workspace_query


def test_preference_question_about_article_does_not_route_to_file_search() -> None:
    route = route_workspace_query(prompt="你最喜欢顾源源文章当中的哪一篇", client_id="client_1")

    assert route.workflow == "synthesis"
    assert route.generationMode != "no_generation"
    assert route.shouldGenerateAnswer is True


def test_explicit_article_source_search_still_routes_to_file_search() -> None:
    route = route_workspace_query(prompt="帮我找顾源源文章的原文", client_id="client_1")

    assert route.workflow == "file_search"
    assert route.generationMode == "no_generation"


def test_missing_fact_instruction_does_not_treat_not_found_as_file_search() -> None:
    route = route_workspace_query(
        prompt=(
            "请告诉我董事会通过的办公室租金精确金额。只能引用资料正文；"
            "如果资料未写，明确说未找到，不得推测。"
        ),
        client_id="client_1",
    )

    assert route.workflow == "synthesis"
    assert route.generationMode != "no_generation"
    assert route.shouldGenerateAnswer is True


def test_explicit_not_file_location_instruction_stays_in_answer_workflow() -> None:
    route = route_workspace_query(
        prompt=(
            "普通资料库检索，不是文件定位。请严格按四份原文做四行表格，"
            "每行标文件名与章节。"
        ),
        client_id="client_1",
    )

    assert route.workflow == "synthesis"
    assert route.generationMode != "no_generation"
    assert route.shouldGenerateAnswer is True
