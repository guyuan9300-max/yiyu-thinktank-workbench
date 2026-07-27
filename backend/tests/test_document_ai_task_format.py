from __future__ import annotations

from pathlib import Path
from threading import Event, Thread

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.ai import AiHealth, AiInvocationError, AiResolvedProfile
from app.services.editor_ai import OPERATIONS


def _valid_task_document(title: str = "整理会议行动项") -> str:
    return (
        "## 任务 1\n"
        f"- 标题：{title}\n"
        "- 任务背景：待补充背景\n"
        "- 负责人：待选负责人\n"
        "- 协作者：待选协作者\n"
        "- 开始日期：待定日期\n"
        "- 截止日期：待定日期\n"
        "- 优先级：待定优先级\n"
        "- 客户：未关联客户\n"
        "- 项目：未关联项目\n"
        "- 事件线：未关联事件线\n"
        "- 部门计划：未关联计划\n"
        "- 来源材料：会议要求整理行动项"
    )


def _create_client(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "智能任务格式化测试客户",
            "alias": "任务格式化测试",
            "domain": "协作办公",
            "type": "内部陪伴",
            "intro": "只用于验证文档 source-only 任务格式化。",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _route_closure_cell(client: TestClient, name: str):  # type: ignore[no-untyped-def]
    endpoint = next(
        route.endpoint
        for route in client.app.routes
        if getattr(route, "path", "") == "/api/v1/clients/{client_id}/documents/ai-action"
    )
    closure = dict(zip(endpoint.__code__.co_freevars, endpoint.__closure__ or ()))
    return closure[name]


def test_task_format_operation_is_faithful_source_only_full_replacement() -> None:
    operation = OPERATIONS["task_format"]

    assert operation.faithful is True
    assert operation.allowed_contexts == ("selection_only",)
    assert operation.default_contexts == ("selection_only",)
    assert operation.output_format == "markdown_replace"
    assert "只依据" in operation.system
    assert "不得猜测" in operation.system
    assert "文件名、页码和引用标签必须逐字复制原文" in operation.system
    for placeholder in (
        "待选负责人",
        "待定日期",
        "未关联客户",
        "未关联项目",
        "未关联事件线",
        "未关联计划",
    ):
        assert placeholder in operation.system


def test_task_format_uses_only_selection_and_never_calls_rag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        calls: list[dict[str, object]] = []

        def fail_if_rag_is_called(**kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError(f"task_format must not call RAG: {kwargs}")

        monkeypatch.setattr(
            _route_closure_cell(client, "resolve_chat_answer_data_center_primary"),
            "cell_contents",
            fail_if_rag_is_called,
        )

        def generate_source_only(
            prompt: str,
            system_instruction: str,
            *,
            timeout_seconds: float,
            max_tokens: int,
        ) -> str:
            calls.append(
                {
                    "prompt": prompt,
                    "system_instruction": system_instruction,
                    "timeout_seconds": timeout_seconds,
                    "max_tokens": max_tokens,
                }
            )
            return _valid_task_document()

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            generate_source_only,
        )

        selected_source = "会议决定：周五前整理会议行动项；原文没有写负责人。"
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={
                "action": "task_format",
                "content": "DECOY_DOCUMENT_CONTENT",
                "selectionText": selected_source,
                "userRequest": "请把负责人补成并未出现在原文里的王明",
                "creativityMode": "creative",
                "contextSources": [{"type": "client_materials", "refId": "doc-decoy"}],
                "workingDocumentIds": ["doc-decoy"],
            },
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["action"] == "task_format"
        assert payload["targetScope"] == "full_doc"
        assert payload["effectiveCreativity"] == "strict"
        assert payload["sources"] == []
        assert payload["content"].startswith("## 任务 1")
        assert len(calls) == 1
        call = calls[0]
        assert selected_source in str(call["prompt"])
        assert "DECOY_DOCUMENT_CONTENT" not in str(call["prompt"])
        assert "王明" not in str(call["prompt"])
        assert "doc-decoy" not in str(call["prompt"])
        assert call["system_instruction"] == OPERATIONS["task_format"].system


def test_task_format_without_selection_uses_document_as_the_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        prompts: list[str] = []

        def generate_source_only(
            prompt: str,
            system_instruction: str,
            *,
            timeout_seconds: float,
            max_tokens: int,
        ) -> str:
            prompts.append(prompt)
            return _valid_task_document("整理原文")

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            generate_source_only,
        )

        source = "请把这段完整文档整理成任务。"
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": source, "selectionText": ""},
        )

        assert response.status_code == 200, response.text
        assert response.json()["targetScope"] == "full_doc"
        assert prompts and source in prompts[0]


def test_task_format_rejects_openclaw_agent_sessions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An agent session cannot prove the direct, source-only provider boundary."""
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        ai = client.app.state.app_state.ai
        monkeypatch.setattr(
            ai,
            "_health_for_task",
            lambda task_kind: AiHealth(
                provider="openclaw",
                provider_label="OpenClaw",
                base_url="",
                model="openai-codex/gpt-5.4",
                ready=True,
                detail="ready",
                credential_source="local-binary",
            ),
        )
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": "行动项甲", "selectionText": "行动项甲"},
        )
        assert response.status_code == 503, response.text


def test_task_format_uses_direct_stateless_provider_roles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data-direct")) as client:
        client_id = _create_client(client)
        ai = client.app.state.app_state.ai
        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            ai,
            "_health_for_task",
            lambda task_kind: AiHealth(
                provider="openai_compatible",
                provider_label="豆包",
                base_url="https://example.invalid/api/v3",
                model="direct-model",
                ready=True,
                detail="ready",
                credential_source="test",
            ),
        )

        def fake_direct_generate(**kwargs):  # type: ignore[no-untyped-def]
            captured.append(kwargs)
            return _valid_task_document()

        monkeypatch.setattr(ai, "_qwen_generate", fake_direct_generate)
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": "会议要求整理行动项。"},
        )

        assert response.status_code == 200, response.text
        assert len(captured) == 1
        assert captured[0]["system_instruction"] == OPERATIONS["task_format"].system
        assert "【唯一来源原文】" in str(captured[0]["prompt"])
        assert captured[0]["task_kind"] == "fast_structured"
        assert captured[0]["single_attempt"] is True


def test_source_only_generation_allows_only_one_in_flight_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data-single-flight")) as client:
        ai = client.app.state.app_state.ai
        started = Event()
        release = Event()
        calls = 0
        first_result: list[str] = []

        monkeypatch.setattr(
            ai,
            "_health_for_task",
            lambda task_kind: AiHealth(
                provider="openai_compatible",
                provider_label="豆包",
                base_url="https://example.invalid/api/v3",
                model="direct-model",
                ready=True,
                detail="ready",
                credential_source="test",
            ),
        )

        def blocking_generate(**kwargs):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                assert release.wait(3)
            return _valid_task_document()

        monkeypatch.setattr(ai, "_qwen_generate", blocking_generate)
        worker = Thread(
            target=lambda: first_result.append(
                ai.generate_source_only_text_response("原文", "系统约束")
            )
        )
        worker.start()
        assert started.wait(2)
        try:
            with pytest.raises(AiInvocationError, match="仍在处理中"):
                ai.generate_source_only_text_response("另一段原文", "系统约束")
        finally:
            release.set()
            worker.join(timeout=3)

        assert not worker.is_alive()
        assert calls == 1
        assert first_result == [_valid_task_document()]


def test_qwen_single_attempt_does_not_retry_or_switch_candidates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data-one-provider-call")) as client:
        ai = client.app.state.app_state.ai
        candidates = [
            AiResolvedProfile(
                profile_key=f"candidate-{index}",
                provider="openai_compatible",
                provider_label=f"候选 {index}",
                base_url=f"https://candidate-{index}.invalid/v1",
                model=f"model-{index}",
                api_key="test-key",
                credential_source="test",
                fingerprint=None,
                capability="fast_structured",
                is_local=False,
            )
            for index in (1, 2)
        ]
        post_calls: list[str] = []

        class FailingClient:
            def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
                pass

            def __enter__(self):  # type: ignore[no-untyped-def]
                return self

            def __exit__(self, *args):  # type: ignore[no-untyped-def]
                return False

            def post(self, url, **kwargs):  # type: ignore[no-untyped-def]
                post_calls.append(str(url))
                raise httpx.ConnectError("transient connection failure")

        monkeypatch.setattr(ai, "_resolve_llm_candidates", lambda **kwargs: candidates)
        monkeypatch.setattr(ai, "_profile_is_usable", lambda profile: True)
        monkeypatch.setattr("app.services.ai.httpx.Client", FailingClient)

        with pytest.raises(RuntimeError):
            ai._qwen_generate(
                prompt="原文",
                system_instruction="系统约束",
                response_schema=None,
                task_kind="fast_structured",
                single_attempt=True,
            )

        assert post_calls == ["https://candidate-1.invalid/v1/chat/completions"]


@pytest.mark.parametrize(
    ("provider", "ready"),
    [
        ("mock", True),
        ("openai_compatible", False),
    ],
)
def test_task_format_fails_closed_when_real_provider_is_not_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: str,
    ready: bool,
) -> None:
    """A mock/not-ready provider must not manufacture a successful task document."""
    with TestClient(create_app(tmp_path / f"data-{provider}")) as client:
        client_id = _create_client(client)
        ai = client.app.state.app_state.ai
        monkeypatch.setattr(
            ai,
            "_health_for_task",
            lambda task_kind: AiHealth(
                provider=provider,
                provider_label=provider,
                base_url="",
                model="mock-model",
                ready=ready,
                detail="provider unavailable",
                credential_source="unavailable",
            ),
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={
                "action": "task_format",
                "content": "会议要求整理行动项。",
                "selectionText": "会议要求整理行动项。",
            },
        )

        assert response.status_code == 503, response.text


def test_task_format_does_not_write_business_tables(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A transient AI rewrite is not a persisted business activity."""
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        db = client.app.state.app_state.db
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            lambda *args, **kwargs: _valid_task_document(),
        )
        protected_tables = ("tasks", "event_lines", "documents", "activity_logs")
        before = {
            table: int(db.scalar(f"SELECT COUNT(*) FROM {table}") or 0)
            for table in protected_tables
        }

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={
                "action": "task_format",
                "content": "会议要求整理行动项。",
                "selectionText": "会议要求整理行动项。",
            },
        )

        assert response.status_code == 200, response.text
        after = {
            table: int(db.scalar(f"SELECT COUNT(*) FROM {table}") or 0)
            for table in protected_tables
        }
        assert after == before


def test_task_format_rejects_malformed_model_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data-malformed")) as client:
        client_id = _create_client(client)
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            lambda *args, **kwargs: "已整理好一版内部判断。",
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": "整理行动项"},
        )

        assert response.status_code == 502, response.text
        assert "格式不完整" in response.text


@pytest.mark.parametrize(
    "malformed_output",
    [
        "前言：以下是任务。\n" + _valid_task_document(),
        _valid_task_document() + "\n\n补充说明：请确认。",
        _valid_task_document()
        + "\n\n"
        + _valid_task_document("第二条").replace("## 任务 1", "## 任务 3"),
        "## 未识别到可执行任务\n原文没有行动项。\n\n" + _valid_task_document(),
    ],
)
def test_task_format_rejects_extra_text_gaps_and_conflicting_sections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    malformed_output: str,
) -> None:
    with TestClient(create_app(tmp_path / "data-strict-output")) as client:
        client_id = _create_client(client)
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            lambda *args, **kwargs: malformed_output,
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": "整理行动项"},
        )

        assert response.status_code == 502, response.text


@pytest.mark.parametrize(
    ("model_output", "expected_status"),
    [
        ("## 未识别到可执行任务\n原文没有明确的可执行任务。", 200),
        (
            "## 未识别到可执行任务\n原文没有明确的可执行任务。\n补充说明：可以继续讨论。",
            502,
        ),
        (
            "## 未识别到可执行任务\n### 补充说明\n原文没有明确的可执行任务。",
            502,
        ),
    ],
)
def test_task_format_no_task_output_is_exactly_one_heading_and_one_explanation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model_output: str,
    expected_status: int,
) -> None:
    with TestClient(create_app(tmp_path / "data-no-task-output")) as client:
        client_id = _create_client(client)
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            lambda *args, **kwargs: model_output,
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": "这是一段没有行动项的原文。"},
        )

        assert response.status_code == expected_status, response.text


def test_task_format_does_not_expose_provider_error_details(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data-error-safety")) as client:
        client_id = _create_client(client)

        def fail_with_private_detail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("SECRET_SENTINEL /Users/private/config.json")

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            fail_with_private_detail,
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={"action": "task_format", "content": "整理行动项"},
        )

        assert response.status_code == 503, response.text
        assert "SECRET_SENTINEL" not in response.text
        assert "/Users/private" not in response.text


@pytest.mark.parametrize(
    ("content", "selection_text"),
    [
        ("正文", "选" * 12001),
        ("文" * 12001, ""),
    ],
)
def test_task_format_rejects_oversized_source_instead_of_truncating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str,
    selection_text: str,
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        called = False

        def should_not_generate(*args, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal called
            called = True
            raise AssertionError("oversized source must be rejected before model invocation")

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_source_only_text_response",
            should_not_generate,
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={
                "action": "task_format",
                "content": content,
                "selectionText": selection_text,
            },
        )

        assert response.status_code == 413, response.text
        assert "12000" in response.text
        assert called is False
