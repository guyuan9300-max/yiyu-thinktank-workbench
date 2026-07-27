from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.local_asr import model_downloader
from app.services.local_asr.model_paths import (
    SPEAKER_EMBEDDING_MODEL_NAME,
    SPEAKER_SEGMENTATION_MODEL_NAME,
)


class _FakeManager:
    def status(self):
        return SimpleNamespace(
            in_progress=True,
            bytes_downloaded=123,
            bytes_total=456,
            current_file="model.onnx",
            current_model=SPEAKER_SEGMENTATION_MODEL_NAME,
            pending_models=[SPEAKER_EMBEDDING_MODEL_NAME],
            completed_models=[],
            completed=False,
            error_message=None,
            elapsed_seconds=3.5,
        )


def test_shared_asr_manager_status_identifies_the_active_model(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(model_downloader, "get_download_manager", lambda: _FakeManager())
    with TestClient(create_app(tmp_path / "data")) as client:
        sense_voice = client.get("/api/v1/local-asr/model/status")
        assert sense_voice.status_code == 200, sense_voice.text
        payload = sense_voice.json()
        assert payload["downloadCurrentModel"] == SPEAKER_SEGMENTATION_MODEL_NAME
        assert payload["downloadPendingModels"] == [SPEAKER_EMBEDDING_MODEL_NAME]

        diarization = client.get("/api/v1/local-asr/diarization/status")
        assert diarization.status_code == 200, diarization.text
        assert diarization.json()["downloadCurrentModel"] == SPEAKER_SEGMENTATION_MODEL_NAME
