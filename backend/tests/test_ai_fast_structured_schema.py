from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.services.ai as ai_module
from app.db import Database
from app.services.ai import AiHealth, AiInvocationError, AiResolvedProfile, AiService


class _FakeStreamResponse:
    def __init__(
        self,
        *,
        lines: list[str],
        state: dict[str, Any],
        line_delay_seconds: float = 0.0,
        terminal_error: Exception | None = None,
    ) -> None:
        self._lines = lines
        self._state = state
        self._line_delay_seconds = line_delay_seconds
        self._terminal_error = terminal_error

    async def __aenter__(self) -> "_FakeStreamResponse":
        self._state["response_entered"] = True
        return self

    async def __aexit__(self, *_args: object) -> None:
        self._state["response_closed"] = True

    def raise_for_status(self) -> None:
        self._state["status_checked"] = True

    async def aiter_lines(self):
        for line in self._lines:
            if self._line_delay_seconds:
                await asyncio.sleep(self._line_delay_seconds)
            yield line
        if self._terminal_error is not None:
            raise self._terminal_error


def _install_fake_async_client(
    monkeypatch,
    *,
    lines: list[str],
    line_delay_seconds: float = 0.0,
    terminal_error: Exception | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {}
    response = _FakeStreamResponse(
        lines=lines,
        state=state,
        line_delay_seconds=line_delay_seconds,
        terminal_error=terminal_error,
    )

    class _FakeAsyncClient:
        def __init__(self, **kwargs: object) -> None:
            state["client_kwargs"] = kwargs

        async def __aenter__(self) -> "_FakeAsyncClient":
            state["client_entered"] = True
            return self

        async def __aexit__(self, *_args: object) -> None:
            state["client_closed"] = True

        def stream(self, method: str, url: str, **kwargs: object) -> _FakeStreamResponse:
            state["request"] = {"method": method, "url": url, **kwargs}
            return response

    monkeypatch.setattr(ai_module.httpx, "AsyncClient", _FakeAsyncClient)
    return state


def _strict_stream_service(monkeypatch, db_path: Path) -> AiService:
    service = AiService(Database(db_path), {"qwen": SimpleNamespace()})
    profile = AiResolvedProfile(
        profile_key="online_primary",
        provider="openai_compatible",
        provider_label="测试模型",
        base_url="https://model.example.test/v1",
        model="strict-stream-test",
        api_key="test-only-key",
        credential_source="test",
        fingerprint=None,
        capability="fast_structured",
        is_local=False,
    )
    monkeypatch.setattr(service, "_resolve_llm_candidates", lambda **_kwargs: [profile])
    monkeypatch.setattr(service, "_record_resolved_profile", lambda _profile: None)
    return service


def _strict_stream_call(
    service: AiService,
    *,
    timeout_seconds: float = 1.0,
) -> dict[str, object]:
    return service._qwen_generate_structured_streaming(
        prompt="生成项目候选稿",
        system_instruction="只基于资料生成",
        response_schema=service._structured_schema(),
        timeout_seconds=timeout_seconds,
        max_tokens=900,
        temperature=0.24,
        top_p=0.86,
        enable_thinking=False,
        task_kind="fast_structured",
    )


def test_fast_structured_passes_schema_and_preserves_named_fields(
    monkeypatch,
    tmp_path: Path,
) -> None:
    service = AiService(Database(tmp_path / "ai.db"), {"qwen": SimpleNamespace()})
    monkeypatch.setattr(
        service,
        "_health_for_task",
        lambda _task: AiHealth(
            provider="qwen",
            provider_label="Qwen",
            base_url="https://model.example.test",
            model="qwen-test",
            ready=True,
            detail="ok",
            credential_source="test",
        ),
    )
    captured: dict[str, object] = {}

    def _generate(**kwargs: object) -> dict[str, str]:
        captured.update(kwargs)
        return {
            "judgment": "这是执行摘要。",
            "content": "# 正文\n\n这是候选正文。",
            "analysis": "缺少预算明细",
            "actions": "项目计划书",
            "timeline": "补齐资料后再确认。",
        }

    monkeypatch.setattr(service, "_qwen_generate", _generate)

    result = service.generate_fast_structured(
        "生成项目候选稿",
        "只基于资料生成",
        timeout_seconds=40.0,
    )

    assert captured["response_schema"] == service._structured_schema()
    assert captured["single_attempt"] is True
    assert captured["timeout_seconds"] == 40.0
    assert result.judgment == "这是执行摘要。"
    assert result.content == "# 正文\n\n这是候选正文。"
    assert result.analysis == "缺少预算明细"
    assert result.actions == "项目计划书"
    assert result.timeline == "补齐资料后再确认。"


def test_fast_structured_streaming_collects_full_json_before_validation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    service = AiService(Database(tmp_path / "ai-streaming.db"), {"qwen": SimpleNamespace()})
    monkeypatch.setattr(
        service,
        "_health_for_task",
        lambda _task: AiHealth(
            provider="qwen",
            provider_label="Qwen",
            base_url="https://model.example.test",
            model="qwen-test",
            ready=True,
            detail="ok",
            credential_source="test",
        ),
    )
    captured: dict[str, object] = {}

    def _stream(**kwargs: object) -> dict[str, str]:
        captured.update(kwargs)
        return {
            "judgment": "流式执行摘要。",
            "content": "# 正文\n\n流式候选正文。",
            "analysis": "缺少预算明细",
            "actions": "项目计划书",
            "timeline": "补齐资料后再确认。",
        }

    monkeypatch.setattr(service, "_qwen_generate_structured_streaming", _stream)

    result = service.generate_fast_structured(
        "生成项目候选稿",
        "只基于资料生成",
        timeout_seconds=50.0,
        max_tokens=900,
        streaming=True,
    )

    assert captured["response_schema"] == service._structured_schema()
    assert captured["timeout_seconds"] == 50.0
    assert captured["max_tokens"] == 900
    assert result.judgment == "流式执行摘要。"
    assert result.content == "# 正文\n\n流式候选正文。"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {
            "judgment": "执行摘要",
            "content": "# 正文\n\n候选正文",
            "analysis": "缺少预算明细",
        },
        {
            "judgment": "执行摘要",
            "content": [],
            "analysis": "缺少预算明细",
            "actions": "项目计划书",
            "timeline": "补齐资料后再确认。",
        },
        {
            "judgment": "执行摘要",
            "content": "   ",
            "analysis": "缺少预算明细",
            "actions": "项目计划书",
            "timeline": "补齐资料后再确认。",
        },
    ],
    ids=["empty-object", "missing-fields", "wrong-field-type", "blank-content"],
)
def test_fast_structured_rejects_nonconforming_payloads(
    monkeypatch,
    tmp_path: Path,
    payload: dict[str, object],
) -> None:
    """Invalid model output must never be promoted into a successful DNA draft."""

    service = AiService(Database(tmp_path / "ai-invalid.db"), {"qwen": SimpleNamespace()})
    monkeypatch.setattr(
        service,
        "_health_for_task",
        lambda _task: AiHealth(
            provider="qwen",
            provider_label="Qwen",
            base_url="https://model.example.test",
            model="qwen-test",
            ready=True,
            detail="ok",
            credential_source="test",
        ),
    )
    monkeypatch.setattr(service, "_qwen_generate", lambda **_kwargs: payload)

    with pytest.raises(AiInvocationError):
        service.generate_fast_structured(
            "生成项目候选稿",
            "只基于资料生成",
            timeout_seconds=40.0,
        )


def test_strict_structured_stream_accepts_fragmented_sse_only_after_stop_and_done(
    monkeypatch,
    tmp_path: Path,
) -> None:
    service = _strict_stream_service(monkeypatch, tmp_path / "strict-success.db")
    expected = {
        "judgment": "流式执行摘要。",
        "content": "# 正文\n\n这是完整候选正文。",
        "analysis": "缺少预算明细",
        "actions": "项目计划书",
        "timeline": "补齐资料后再确认。",
    }
    raw_json = json.dumps(expected, ensure_ascii=False)
    fragments = [raw_json[:19], raw_json[19:57], raw_json[57:]]
    lines = [
        "data: "
        + json.dumps(
            {"choices": [{"delta": {"content": fragment}, "finish_reason": None}]},
            ensure_ascii=False,
        )
        for fragment in fragments
    ]
    lines.extend(
        [
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
    )
    state = _install_fake_async_client(monkeypatch, lines=lines)

    result = _strict_stream_call(service)

    assert result == expected
    request = state["request"]
    assert request["method"] == "POST"
    assert request["url"] == "https://model.example.test/v1/chat/completions"
    assert request["json"]["stream"] is True
    assert request["json"]["response_format"]["json_schema"]["strict"] is True
    assert state["response_closed"] is True
    assert state["client_closed"] is True


def test_strict_structured_stream_rejects_complete_json_without_done(
    monkeypatch,
    tmp_path: Path,
) -> None:
    service = _strict_stream_service(monkeypatch, tmp_path / "strict-no-done.db")
    payload = json.dumps(
        {
            "judgment": "执行摘要",
            "content": "候选正文",
            "analysis": "资料分析",
            "actions": "下一步",
            "timeline": "时间线",
        },
        ensure_ascii=False,
    )
    state = _install_fake_async_client(
        monkeypatch,
        lines=[
            "data: "
            + json.dumps(
                {"choices": [{"delta": {"content": payload}, "finish_reason": "stop"}]},
                ensure_ascii=False,
            )
        ],
    )

    with pytest.raises(RuntimeError, match=r"未收到 \[DONE\]"):
        _strict_stream_call(service)

    assert state["response_closed"] is True
    assert state["client_closed"] is True


@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
def test_strict_structured_stream_rejects_non_stop_finish_reason(
    monkeypatch,
    tmp_path: Path,
    finish_reason: str,
) -> None:
    service = _strict_stream_service(
        monkeypatch,
        tmp_path / f"strict-{finish_reason}.db",
    )
    state = _install_fake_async_client(
        monkeypatch,
        lines=[
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {
                            "delta": {"content": '{"judgment":"不完整"}'},
                            "finish_reason": finish_reason,
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            "data: [DONE]",
        ],
    )

    with pytest.raises(RuntimeError, match=f"finish_reason={finish_reason}"):
        _strict_stream_call(service)

    assert state["response_closed"] is True
    assert state["client_closed"] is True


def test_strict_structured_stream_absolute_timeout_closes_response(
    monkeypatch,
    tmp_path: Path,
) -> None:
    service = _strict_stream_service(monkeypatch, tmp_path / "strict-timeout.db")
    state = _install_fake_async_client(
        monkeypatch,
        lines=["data: delayed"],
        line_delay_seconds=1.0,
    )

    with pytest.raises(RuntimeError, match="超过绝对时限"):
        _strict_stream_call(service, timeout_seconds=0.01)

    assert state["response_entered"] is True
    assert state["response_closed"] is True
    assert state["client_closed"] is True


def test_strict_structured_stream_disconnect_never_returns_partial_result(
    monkeypatch,
    tmp_path: Path,
) -> None:
    service = _strict_stream_service(monkeypatch, tmp_path / "strict-disconnect.db")
    state = _install_fake_async_client(
        monkeypatch,
        lines=[
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {
                            "delta": {"content": '{"judgment":"半截内容'},
                            "finish_reason": None,
                        }
                    ]
                },
                ensure_ascii=False,
            )
        ],
        terminal_error=ConnectionError("模拟连接中断"),
    )

    with pytest.raises(RuntimeError, match="模拟连接中断"):
        _strict_stream_call(service)

    assert state["response_closed"] is True
    assert state["client_closed"] is True
