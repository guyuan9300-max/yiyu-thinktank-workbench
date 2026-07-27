from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.speech_recognition import TranscriptionResult, TranscriptionSegment
from app.services.speech_recognition import configured_transcription as configured


class _FakeStorageProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def upload_file(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(url="https://storage.example/audio.wav")


class _FakeSpeechProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def transcribe_file(self, **kwargs):
        self.calls.append(kwargs)
        return TranscriptionResult(
            text="合成转写",
            segments=[TranscriptionSegment(start_ms=0, end_ms=900, text="合成转写", speaker_id="说话人A")],
            language="zh-CN",
            duration_ms=900,
            provider="volcano",
            model_id="bigmodel",
        )


def test_enabled_online_provider_uploads_then_transcribes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"RIFF-test")
    storage_provider = _FakeStorageProvider()
    speech_provider = _FakeSpeechProvider()

    monkeypatch.setattr(
        configured,
        "get_speech_model_settings",
        lambda _db: SimpleNamespace(
            provider="volcano",
            enabled=True,
            credentials={"app_id": "app", "access_token": "token"},
            modelId="bigmodel",
            extraConfig={"resource_id": "volc.bigasr.auc"},
        ),
    )
    monkeypatch.setattr(
        configured,
        "get_object_storage_settings",
        lambda _db: SimpleNamespace(
            provider="volcano_tos",
            enabled=True,
            credentials={"access_key_id": "ak", "secret_access_key": "sk"},
            extraConfig={"bucket": "bucket"},
        ),
    )
    monkeypatch.setattr(configured, "get_object_storage_provider", lambda _name: storage_provider)
    monkeypatch.setattr(configured, "get_speech_provider", lambda _name: speech_provider)

    outcome = configured.transcribe_with_configured_online_provider(object(), str(audio_path))

    assert outcome is not None
    assert outcome.result.text == "合成转写"
    assert outcome.source_format == "wav"
    assert storage_provider.calls[0]["local_path"] == str(audio_path.resolve())
    assert str(storage_provider.calls[0]["object_key"]).startswith("yiyu-recordings/")
    assert speech_provider.calls[0]["audio_path"] == "https://storage.example/audio.wav"


@pytest.mark.parametrize(
    ("provider", "enabled"),
    [("", False), ("local_sensevoice", False), ("local_sensevoice", True), ("volcano", False)],
)
def test_local_or_disabled_configuration_keeps_sensevoice_fallback(
    provider: str,
    enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        configured,
        "get_speech_model_settings",
        lambda _db: SimpleNamespace(provider=provider, enabled=enabled),
    )

    assert configured.transcribe_with_configured_online_provider(object(), "/not/read.wav") is None


def test_online_provider_requires_enabled_object_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audio_path = tmp_path / "sample.wav"
    audio_path.write_bytes(b"RIFF-test")
    monkeypatch.setattr(
        configured,
        "get_speech_model_settings",
        lambda _db: SimpleNamespace(
            provider="volcano",
            enabled=True,
            credentials={},
            modelId="bigmodel",
            extraConfig={},
        ),
    )
    monkeypatch.setattr(
        configured,
        "get_object_storage_settings",
        lambda _db: SimpleNamespace(provider="", enabled=False),
    )
    monkeypatch.setattr(configured, "get_speech_provider", lambda _name: _FakeSpeechProvider())

    with pytest.raises(RuntimeError, match="先启用对象存储"):
        configured.transcribe_with_configured_online_provider(object(), str(audio_path))
