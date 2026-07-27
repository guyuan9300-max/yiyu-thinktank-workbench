from __future__ import annotations

from types import SimpleNamespace

from app.services.ai import AiService


def test_strategic_insights_use_complete_non_native_schema_stream(
    monkeypatch,
) -> None:
    service = AiService.__new__(AiService)
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        service,
        "get_health",
        lambda: SimpleNamespace(ready=True),
    )

    def stream(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"insights": []}

    monkeypatch.setattr(
        service,
        "_qwen_generate_structured_streaming",
        stream,
    )
    monkeypatch.setattr(
        service,
        "_qwen_generate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("strategic insight must not use non-stream retries")
        ),
    )

    result = service.generate_strategic_insights(
        context_pack={
            "stableBase": [{"sourceId": "stable-1", "text": "稳定底座"}],
            "dynamicSignals": [{"sourceId": "dynamic-1", "text": "动态信号"}],
        },
        limit=4,
    )

    assert result == {"insights": []}
    assert captured["max_tokens"] == 5200
    assert captured["use_native_json_schema"] is False
    assert captured["task_kind"] == "default"
