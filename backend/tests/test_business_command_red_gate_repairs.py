from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from docx import Document

from tests.test_business_command_http_gate import (
    _client_record,
    _headers,
    _make_client,
    _proposal,
    _rebind_role,
    _seed_document,
    _workspace,
)
from tests.verified_workspace import bind_verified_organization_identity


def _docx_text(path: Path) -> str:
    return "\n".join(paragraph.text for paragraph in Document(path).paragraphs)


def test_document_read_requires_current_client_and_private_owner_or_privileged_role(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "document-read-red-gates")
        client_id = _client_record(client, "私密文档客户")
        other_client_id = _client_record(client, "切换后的客户")
        document_id, _ = _seed_document(client, tmp_path, client_id)
        state = client.app.state.app_state
        state.db.execute(
            "UPDATE documents SET visibility_scope='private' WHERE id=?",
            (document_id,),
        )

        # 旧调用不能只凭文档编号读取；错误的当前客户也必须失败。
        assert client.get(f"/api/v1/documents/{document_id}/text").status_code == 409
        assert client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": other_client_id},
        ).status_code == 409

        # 私密文档所有者可以读，同组织普通非所有者不能读。
        owner = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert owner.status_code == 200, owner.text
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=organization_id,
            user_id="user_other",
            primary_role="employee",
            online=False,
        )
        denied = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert denied.status_code == 403, denied.text

        # 组织特权角色仍可执行必要的治理读取。
        _rebind_role(client, sandbox_id, organization_id, "admin")
        privileged = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert privileged.status_code == 200, privileged.text


def test_promoted_draft_rejects_fresh_revision_and_concurrent_second_effect(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "proposal-adopt-red-gates")
        client_id = _client_record(client, "提案采纳客户")
        draft = _proposal(client, client_id)
        endpoint = f"/api/v1/data-center/proposal-drafts/{draft.id}/promote"
        body = {"promoteTo": "task", "createdBy": "user_owner"}

        first = client.post(endpoint, json=body, headers=_headers(client_id, str(draft.revision)))
        assert first.status_code == 200, first.text
        fresh_revision = str(first.json()["draft"]["revision"])
        second = client.post(endpoint, json=body, headers=_headers(client_id, fresh_revision))
        assert second.status_code == 409, second.text
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type='data_center_proposal_draft' AND source_id=?",
            (draft.id,),
        ) == 1

        concurrent_draft = _proposal(client, client_id)
        concurrent_endpoint = f"/api/v1/data-center/proposal-drafts/{concurrent_draft.id}/promote"
        start = Event()

        def adopt_once():
            start.wait(timeout=2)
            return client.post(
                concurrent_endpoint,
                json=body,
                headers=_headers(client_id, str(concurrent_draft.revision)),
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(adopt_once) for _ in range(2)]
            start.set()
            responses = [future.result(timeout=10) for future in futures]

        assert sorted(response.status_code for response in responses) == [200, 409]
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type='data_center_proposal_draft' AND source_id=?",
            (concurrent_draft.id,),
        ) == 1


def test_document_overwrite_restores_file_and_metadata_when_db_update_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "document-rollback-red-gate")
        client_id = _client_record(client, "文档回滚客户")
        document_id, path = _seed_document(client, tmp_path, client_id)
        opened = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        revision = str(opened.json()["revision"])
        state = client.app.state.app_state
        before = state.db.fetchone("SELECT title, excerpt FROM documents WHERE id=?", (document_id,))
        original_execute = state.db.execute

        def fail_metadata_update(query: str, params: tuple = ()) -> None:
            if "UPDATE documents SET title" in " ".join(str(query).split()):
                raise RuntimeError("injected document metadata failure")
            original_execute(query, params)

        monkeypatch.setattr(state.db, "execute", fail_metadata_update)
        response = client.patch(
            f"/api/v1/documents/{document_id}/content",
            json={"title": "不应落库", "content": "不应落盘的新正文"},
            headers=_headers(client_id, revision),
        )
        assert response.status_code == 500
        assert "旧版本正文" in _docx_text(path)
        assert "不应落盘的新正文" not in _docx_text(path)
        after = state.db.fetchone("SELECT title, excerpt FROM documents WHERE id=?", (document_id,))
        assert tuple(after) == tuple(before)
        assert not list(path.parent.glob(f".{path.stem}.*.tmp.docx"))
        assert not list(path.parent.glob(f".{path.stem}.*.rollback{path.suffix}"))


def test_document_read_waits_for_same_process_overwrite_and_sees_one_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import link_material_import

    with _make_client(tmp_path / "data") as client:
        _workspace(client, "document-read-write-race")
        client_id = _client_record(client, "文档竞态客户")
        document_id, _ = _seed_document(client, tmp_path, client_id)
        opened = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        revision = str(opened.json()["revision"])
        render_started = Event()
        allow_render = Event()
        original_render = link_material_import.render_polished_markdown_to_docx

        def paused_render(*args, **kwargs):
            render_started.set()
            assert allow_render.wait(timeout=5)
            return original_render(*args, **kwargs)

        monkeypatch.setattr(link_material_import, "render_polished_markdown_to_docx", paused_render)
        with ThreadPoolExecutor(max_workers=2) as executor:
            update_future = executor.submit(
                client.patch,
                f"/api/v1/documents/{document_id}/content",
                json={"title": "竞态后的标题", "content": "竞态后的唯一正文"},
                headers=_headers(client_id, revision),
            )
            assert render_started.wait(timeout=5)
            read_future = executor.submit(
                client.get,
                f"/api/v1/documents/{document_id}/text",
                headers={"X-Yiyu-Client-Id": client_id},
            )
            time.sleep(0.1)
            assert not read_future.done()
            allow_render.set()
            updated = update_future.result(timeout=10)
            reread = read_future.result(timeout=10)

        assert updated.status_code == 200, updated.text
        assert reread.status_code == 200, reread.text
        assert "竞态后的唯一正文" in reread.json()["content"]
        assert reread.json()["revision"] == updated.json()["revision"]
