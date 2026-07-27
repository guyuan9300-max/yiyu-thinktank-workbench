from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def _wait_for_knowledge(client: TestClient, client_id: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    latest: dict[str, object] = {}
    while time.time() < deadline:
        response = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
        assert response.status_code == 200, response.text
        latest = response.json()
        if (
            latest.get("pendingJobs") == 0
            and latest.get("runningJobs") == 0
            and latest.get("lastJobStatus") not in {"queued", "running"}
        ):
            return
        time.sleep(0.05)
    raise AssertionError(f"knowledge worker did not settle: {latest}")


def test_knowledge_search_preserves_stable_evidence_identity_and_source_metadata(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "搜索证据合同客户",
                "alias": "搜索证据合同客户",
                "domain": "公益",
                "type": "内部陪伴",
                "intro": "验证资料搜索不会丢失稳定身份",
                "stage": "推进中",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])

        source = tmp_path / "唯一检索证据.md"
        source.write_text(
            "# 唯一检索证据\n星河校准词用于验证资料搜索返回稳定文件标识和来源元数据。",
            encoding="utf-8",
        )
        imported = client.post(
            "/api/v1/imports",
            json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
        )
        assert imported.status_code == 200, imported.text
        _wait_for_knowledge(client, client_id)

        searched = client.post(
            f"/api/v1/clients/{client_id}/knowledge/search",
            json={"prompt": "星河校准词是什么？"},
        )
        assert searched.status_code == 200, searched.text
        hits = searched.json()["hits"]
        assert hits, searched.text
        hit = next(item for item in hits if "星河校准词" in item["excerpt"])

        assert hit["documentId"]
        assert hit["knowledgeDocumentId"]
        assert hit["v2DocumentId"]
        assert hit["chunkId"]
        assert len({
            hit["documentId"],
            hit["knowledgeDocumentId"],
            hit["v2DocumentId"],
            hit["chunkId"],
        }) == 4
        assert hit["documentFamilyId"]
        assert hit["canonicalKind"] == "raw_file"
        assert hit["originType"]
        assert hit["originId"]
        assert hit["isSearchable"] is True
        assert hit["sourceAvailability"] in {"original_available", "machine_readable_only"}
        assert hit["path"] is None
        assert hit["originalPath"] is None
        assert hit["managedPath"] is None
        assert hit["markdownPath"] is None
        assert "openableKind" in hit
