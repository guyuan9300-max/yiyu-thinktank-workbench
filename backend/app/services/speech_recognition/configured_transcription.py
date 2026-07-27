"""Dispatch a local recording through the explicitly enabled online ASR stack.

The desktop recording API keeps SenseVoice as its safe local default. When an
administrator explicitly enables an online speech provider, this module closes
the existing configuration chain:

local audio -> configured object storage -> public/presigned URL -> ASR provider.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ...db import Database
from ..object_storage.registry import get_provider as get_object_storage_provider
from ..object_storage.settings_store import get_object_storage_settings
from . import TranscriptionResult
from .registry import get_provider as get_speech_provider
from .settings_store import get_speech_model_settings


@dataclass(frozen=True)
class ConfiguredOnlineTranscription:
    result: TranscriptionResult
    elapsed_ms: float
    source_format: str


def transcribe_with_configured_online_provider(
    db: Database,
    audio_path: str,
) -> ConfiguredOnlineTranscription | None:
    """Return ``None`` for the local SenseVoice path, otherwise run online ASR."""

    speech = get_speech_model_settings(db)
    provider_name = str(speech.provider or "").strip()
    if not speech.enabled or provider_name in {"", "local_sensevoice"}:
        return None

    speech_provider = get_speech_provider(provider_name)
    if speech_provider is None:
        raise RuntimeError(f"已启用的语音服务商暂不支持实际转写：{provider_name}")

    local_path = Path(audio_path).expanduser().resolve()
    if not local_path.exists() or not local_path.is_file():
        raise FileNotFoundError(f"录音文件不存在：{local_path}")

    storage = get_object_storage_settings(db)
    storage_provider_name = str(storage.provider or "").strip()
    if not storage.enabled or not storage_provider_name:
        raise RuntimeError("在线语音识别需要先启用对象存储。")
    storage_provider = get_object_storage_provider(storage_provider_name)
    if storage_provider is None:
        raise RuntimeError(f"已启用的对象存储服务商暂不支持文件上传：{storage_provider_name}")

    suffix = local_path.suffix.lower() if local_path.suffix else ".bin"
    object_key = f"yiyu-recordings/{uuid.uuid4().hex}{suffix}"
    uploaded = storage_provider.upload_file(
        local_path=str(local_path),
        object_key=object_key,
        credentials=dict(storage.credentials or {}),
        extra_config=dict(storage.extraConfig or {}),
        expires_seconds=3600,
    )
    if not uploaded.url:
        raise RuntimeError("对象存储未返回可供语音识别读取的音频 URL。")

    started = time.perf_counter()
    result = speech_provider.transcribe_file(
        audio_path=uploaded.url,
        credentials=dict(speech.credentials or {}),
        model_id=str(speech.modelId or ""),
        extra_config=dict(speech.extraConfig or {}),
    )
    return ConfiguredOnlineTranscription(
        result=result,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        source_format=suffix.lstrip("."),
    )
