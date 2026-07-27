from app.services.ai import _is_transient_llm_error, classify_llm_error_kind


def test_provider_disconnect_is_retryable_and_auditable() -> None:
    detail = "Server disconnected without sending a response."

    assert _is_transient_llm_error(detail) is True
    assert classify_llm_error_kind(detail) == "transport_disconnect"
