from __future__ import annotations

from types import SimpleNamespace

from app.services import narrative_generator


def _model_payload() -> dict[str, object]:
    dimension = {
        "narrative": "基于已授权资料生成的测试叙事。",
        "confidence": "medium",
        "confidenceReason": "资料有限",
        "references": [],
        "dataLayerGap": "",
        "openClarifications": [],
        "structuredTodos": [],
    }
    return {
        **{name: dict(dimension) for name in narrative_generator.DIMENSIONS},
        "overallConfidence": 0.6,
    }


def test_long_narrative_uses_one_strict_stream_and_never_non_stream(
    monkeypatch,
) -> None:
    calls: list[dict[str, object]] = []

    class Ai:
        def get_health(self) -> SimpleNamespace:
            return SimpleNamespace(ready=True)

        def _qwen_generate_structured_streaming(self, **kwargs: object) -> dict[str, object]:
            calls.append(kwargs)
            return _model_payload()

        def _qwen_generate(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("long narrative must not use the retrying non-stream path")

        def current_provider(self) -> str:
            return "test-provider"

    monkeypatch.setattr(narrative_generator, "build_user_prompt", lambda _bundle: "user")
    monkeypatch.setattr(narrative_generator, "build_system_prompt", lambda _bundle: "system")
    monkeypatch.setattr(
        "app.services.strategic_context.build_strategic_context_for_prompt",
        lambda _documents: {"prompt_prefix": ""},
    )

    dimensions, overall, provider = narrative_generator.generate_narrative_dimensions(
        Ai(),  # type: ignore[arg-type]
        SimpleNamespace(strategic_documents=[]),  # type: ignore[arg-type]
        enable_clarification_pre_search=False,
    )

    assert len(calls) == 1
    assert calls[0]["response_schema"] is narrative_generator.NARRATIVE_OUTPUT_SCHEMA
    assert calls[0]["max_tokens"] == 14000
    assert calls[0]["use_native_json_schema"] is False
    assert set(dimensions) == set(narrative_generator.DIMENSIONS)
    assert overall == 0.6
    assert provider == "test-provider"


def test_explicit_deterministic_mock_mode_never_calls_http_model(
    monkeypatch,
) -> None:
    class Ai:
        def get_health(self) -> SimpleNamespace:
            return SimpleNamespace(ready=True, provider="mock")

        def _qwen_generate_structured_streaming(self, **_kwargs: object) -> object:
            raise AssertionError("explicit deterministic Mock must not call the model")

    monkeypatch.setenv("YIYU_DETERMINISTIC_MOCK_NARRATIVE", "1")
    bundle = SimpleNamespace(
        client_name="隔离测试客户",
        pending_clarifications=[
            SimpleNamespace(answer="成员甲的澄清"),
            SimpleNamespace(answer="成员乙的澄清"),
        ],
        applied_clarifications=[],
    )

    dimensions, overall, provider = narrative_generator.generate_narrative_dimensions(
        Ai(),  # type: ignore[arg-type]
        bundle,  # type: ignore[arg-type]
        enable_clarification_pre_search=False,
    )

    assert provider == "mock-deterministic-test-only"
    assert overall == 0.0
    assert set(dimensions) == set(narrative_generator.DIMENSIONS)
    assert all(item["confidence"] == "low" for item in dimensions.values())
    assert all("隔离环境确定性 Mock" in item["confidenceReason"] for item in dimensions.values())
    assert "成员甲的澄清" in dimensions["essence"]["narrative"]
    assert "成员乙的澄清" in dimensions["essence"]["narrative"]


def test_mock_provider_without_explicit_flag_still_fails_closed(
    monkeypatch,
) -> None:
    class Ai:
        def get_health(self) -> SimpleNamespace:
            return SimpleNamespace(ready=False, provider="mock")

    monkeypatch.delenv("YIYU_DETERMINISTIC_MOCK_NARRATIVE", raising=False)

    dimensions, overall, provider = narrative_generator.generate_narrative_dimensions(
        Ai(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        enable_clarification_pre_search=False,
    )

    assert provider == "stub"
    assert overall == 0.0
    assert all("AI 未就绪" in item["confidenceReason"] for item in dimensions.values())
