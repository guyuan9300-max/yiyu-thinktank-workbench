from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.lab_workspace_model_gateway as gateway_module
from app.models import AiStructuredResponse
from app.services.lab_workspace_model_gateway import (
    RUN004_MUTATION_OPPOSITION_PROMPT,
    LabWorkspaceModelGateway,
)
from app.services.workspace_answer_input_manifest_v3 import (
    _bind_trusted_resolver_capability,
)


@dataclass(frozen=True)
class _Authority:
    runtime_run_id: str = "cycle004_run004"
    evidence_dir: str = ""
    external_models_enabled: bool = False


class _FakeAi:
    @staticmethod
    def _structured_schema() -> dict:
        return {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "judgment": {"type": "string"},
                "analysis": {"type": "string"},
                "actions": {"type": "string"},
                "timeline": {"type": "string"},
            },
            "required": ["content", "judgment", "analysis", "actions", "timeline"],
            "additionalProperties": False,
        }

    @staticmethod
    def _mock_generate(prompt: str, context: str) -> AiStructuredResponse:
        return AiStructuredResponse(
            content=f"answer:{prompt[:8]}",
            judgment="judgment",
            analysis=f"evidence:{context}",
            actions="action",
            timeline="today",
        )


def _gateway(evidence_dir: str = "") -> LabWorkspaceModelGateway:
    holder: dict[str, LabWorkspaceModelGateway] = {}

    def resolve(request):
        return holder["gateway"].resolve(request)

    capability = _bind_trusted_resolver_capability(
        resolver_id="trusted_context_resolver",
        resolver_version="r3",
        resolve=resolve,
        recheck=lambda _phase, _manifest, _now: {},
        registered_templates={},
    )
    gateway = LabWorkspaceModelGateway(
        db=object(),
        ai_service=_FakeAi(),
        lab_authority=_Authority(evidence_dir=evidence_dir),
        resolver_capability=capability,
    )
    holder["gateway"] = gateway
    return gateway


def _active_receipt(*, version: int = 1):
    return SimpleNamespace(
        document_id="doc_1",
        v2_document_id="v2_1",
        knowledge_document_id="kd_1",
        version_chain_id="chain_1",
        version_number=version,
        source_versions={"source_1": version},
        activation_attempt_id="attempt_1",
        activation_generation=version,
        materialization_receipt_id="materialization_1",
    )


def _generate(
    gateway: LabWorkspaceModelGateway,
    *,
    prompt: str = "星港试验项目的计划是什么？",
):
    return gateway.generate_grounded_answer(
        projection_id="assistant_1",
        run_id="analysis_1",
        client_id="client_1",
        sandbox_id="sandbox_1",
        organization_id="",
        viewer_user_id="user_local_1",
        role="employee",
        department_ids=(),
        include_personal=False,
        user_message_id="user_1",
        user_message_version="prompt_version_1",
        prompt=prompt,
        system_instruction="只根据已授权资料回答。",
        context="星港试验项目计划日期为七月二十八日。",
        document_ids=["doc_1"],
        max_tokens=500,
    )


def test_lab_gateway_binds_live_manifest_exact_request_and_observed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gateway_module,
        "require_active_queryable_document",
        lambda *_args, **_kwargs: _active_receipt(),
    )
    answer, receipt = _generate(_gateway())

    assert answer.content.startswith("answer:")
    assert receipt["contractVersion"] == "yiyu.run004-lab-model-boundary-receipt.v1"
    assert receipt["externalModelsEnabled"] is False
    assert receipt["transport"] == "IN_PROCESS_DETERMINISTIC_EXACT_BYTES"
    assert receipt["inputManifest"]["manifest"]["readyForProvider"] is True
    assert (
        receipt["providerCallBinding"]["exactRequestSha256"]
        == receipt["providerRequest"]["wireSha256"]
    )
    assert (
        receipt["providerAttempt"]["requestReceiptSha256"]
        == receipt["providerRequest"]["requestReceiptSha256"]
    )
    serialized = json.dumps(receipt, ensure_ascii=False)
    assert "星港试验项目的计划是什么" not in serialized
    assert "七月二十八日" not in serialized


def test_lab_gateway_rejects_source_change_between_manifest_and_exact_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"count": 0}

    def changing_source(*_args, **_kwargs):
        calls["count"] += 1
        return _active_receipt(version=calls["count"])

    monkeypatch.setattr(
        gateway_module,
        "require_active_queryable_document",
        changing_source,
    )
    with pytest.raises(ValueError, match="fresh live authority snapshot changed"):
        _generate(_gateway())


def test_lab_gateway_rejects_projection_replay_before_second_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gateway_module,
        "require_active_queryable_document",
        lambda *_args, **_kwargs: _active_receipt(),
    )
    gateway = _gateway()
    _generate(gateway)
    with pytest.raises(ValueError, match="already consumed"):
        _generate(gateway)


def test_lab_gateway_rechecks_source_with_original_viewer_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = []

    def authorize(*_args, **kwargs):
        seen.append(kwargs["actor_scope"])
        return _active_receipt()

    monkeypatch.setattr(
        gateway_module,
        "require_active_queryable_document",
        authorize,
    )
    _generate(_gateway())
    assert len(seen) == 2
    assert all(item.viewer_user_id == "user_local_1" for item in seen)
    assert all(item.role == "employee" for item in seen)
    assert all(item.include_personal is False for item in seen)


def test_lab_gateway_real_late_answer_barrier_is_immutable_and_exactly_bound(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        gateway_module,
        "require_active_queryable_document",
        lambda *_args, **_kwargs: _active_receipt(),
    )
    gateway = _gateway(str(tmp_path))
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            _generate,
            gateway,
            prompt=RUN004_MUTATION_OPPOSITION_PROMPT,
        )
        entered_path = tmp_path / "run004-mutation-model-entered-assistant_1.json"
        deadline = time.monotonic() + 3
        while not entered_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert entered_path.exists()
        entered_raw = entered_path.read_bytes()
        entered = json.loads(entered_raw)
        assert os.stat(entered_path).st_mode & 0o222 == 0
        release_path = tmp_path / "run004-mutation-model-release-assistant_1.json"
        release = {
            "schemaVersion": 1,
            "kind": "yiyu.run004-mutation-model-release.v1",
            "runtimeRunId": "cycle004_run004",
            "projectionId": "assistant_1",
            "enteredMarkerSha256": gateway_module.hashlib.sha256(
                entered_raw
            ).hexdigest(),
        }
        release_path.write_bytes(gateway_module._canonical_bytes(release) + b"\n")
        release_path.chmod(0o444)
        answer, receipt = future.result(timeout=3)
    assert answer.content.startswith("answer:")
    assert entered["exactRequestSha256"] == receipt["providerRequest"]["wireSha256"]
    assert entered["generatedAnswerSha256"] == receipt["answerSha256"]
