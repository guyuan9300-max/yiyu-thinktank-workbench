from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services.knowledge_v2 import _select_team_cloud_reuse_document  # noqa: E402


def test_team_cloud_reuse_requires_one_exact_hash_and_nonempty_markdown() -> None:
    response = {
        "items": [
            {
                "documentKey": "doc-other",
                "v2Document": {
                    "fileContentHash": "other-hash",
                    "markdownContent": "其他正文",
                },
            },
            {
                "documentKey": "doc-target",
                "v2Document": {
                    "fileContentHash": "target-hash",
                    "markdownContent": "团队复用正文",
                },
            },
        ]
    }

    selected = _select_team_cloud_reuse_document(
        response,
        expected_file_content_hash="target-hash",
    )

    assert selected is not None
    assert selected["markdownContent"] == "团队复用正文"


def test_team_cloud_reuse_fails_closed_on_ambiguous_or_empty_projection() -> None:
    ambiguous = {
        "items": [
            {
                "v2Document": {
                    "fileContentHash": "target-hash",
                    "markdownContent": "正文 A",
                }
            },
            {
                "v2Document": {
                    "fileContentHash": "target-hash",
                    "markdownContent": "正文 B",
                }
            },
        ]
    }
    empty = {
        "items": [
            {
                "v2Document": {
                    "fileContentHash": "target-hash",
                    "markdownContent": "",
                }
            }
        ]
    }

    assert (
        _select_team_cloud_reuse_document(
            ambiguous,
            expected_file_content_hash="target-hash",
        )
        is None
    )
    assert (
        _select_team_cloud_reuse_document(
            empty,
            expected_file_content_hash="target-hash",
        )
        is None
    )


def test_team_cloud_reuse_accepts_duplicate_ids_with_identical_body() -> None:
    duplicated = {
        "items": [
            {
                "documentKey": "doc-a",
                "v2Document": {
                    "fileContentHash": "target-hash",
                    "markdownContent": "同一份团队正文",
                },
            },
            {
                "documentKey": "doc-b",
                "v2Document": {
                    "fileContentHash": "target-hash",
                    "markdownContent": "同一份团队正文",
                },
            },
        ]
    }

    selected = _select_team_cloud_reuse_document(
        duplicated,
        expected_file_content_hash="target-hash",
    )

    assert selected is not None
    assert selected["markdownContent"] == "同一份团队正文"
