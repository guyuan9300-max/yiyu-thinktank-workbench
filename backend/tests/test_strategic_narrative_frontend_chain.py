from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app import main as app_main
from app.main import create_app
from app.services import narrative_generator
from app.services.sandbox_registry import activate_sandbox
from tests.verified_workspace import bind_verified_organization_identity


DIMENSIONS = (
    "essence",
    "cooperation",
    "business_intro",
    "people",
    "timeline",
    "next_steps",
)


def _create_client(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": f"故事网客户 {key}",
            "alias": "",
            "domain": "故事网前台闭环测试",
            "type": "公益组织",
            "intro": "仅存在于临时测试数据库",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _generated_dimensions(marker: str) -> dict[str, dict[str, Any]]:
    return {
        dimension: {
            "narrative": f"{dimension} 已吸纳 {marker}",
            "confidence": "high",
            "confidenceReason": "合成模型已消费精确澄清输入",
            "references": [],
            "dataLayerGap": "",
            "openClarifications": [],
            "structuredTodos": [],
        }
        for dimension in DIMENSIONS
    }


def _install_model(monkeypatch, captures: list[dict[str, Any]]) -> None:
    def _generate(_ai, bundle, **_kwargs):
        pending = [
            {
                "dimension": item.dimension,
                "answer": item.answer,
                "answeredBy": item.answered_by,
                "answeredAt": item.answered_at,
            }
            for item in bundle.pending_clarifications
        ]
        applied = [
            {
                "dimension": item.dimension,
                "answer": item.answer,
                "answeredBy": item.answered_by,
                "answeredAt": item.answered_at,
            }
            for item in bundle.applied_clarifications
        ]
        captures.append({"pending": pending, "applied": applied})
        marker = "；".join(item["answer"] for item in [*applied, *pending])
        return _generated_dimensions(marker), 0.96, "synthetic-narrative-model"

    monkeypatch.setattr(
        narrative_generator,
        "generate_narrative_dimensions",
        _generate,
    )


def _clarify(
    client: TestClient,
    client_id: str,
    *,
    answer: str,
    dimension: str = "essence",
    based_on_rev: int = 0,
):
    return client.post(
        f"/api/v1/clients/{client_id}/narrative/clarifications",
        json={
            "dimension": dimension,
            "question": "这段理解准确吗？",
            "answer": answer,
            "basedOnRev": based_on_rev,
        },
    )


def test_local_frontend_chain_consumes_clarification_and_survives_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    data_dir = tmp_path / "data"
    captures: list[dict[str, Any]] = []
    _install_model(monkeypatch, captures)

    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as client:
        client_id = _create_client(client, "local")

        # 首次打开必须给前台一个诚实的六维未生成骨架，不能 503，也不能把
        # clarification-only 镜像误当成已经生成的故事网。
        empty = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert empty.status_code == 200, empty.text
        assert empty.json()["generator"] == "stub_empty_not_generated"
        assert [item["dimension"] for item in empty.json()["dimensions"]] == list(
            DIMENSIONS
        )

        for payload, expected_status in (
            (
                {"dimension": "unknown", "answer": "无效维度"},
                400,
            ),
            (
                {"dimension": "essence", "answer": "   "},
                400,
            ),
            (
                {"dimension": "essence", "answer": "x" * 6001},
                413,
            ),
            (
                {
                    "dimension": "essence",
                    "answer": "不能接受坏版本",
                    "basedOnRev": -1,
                },
                400,
            ),
        ):
            rejected = client.post(
                f"/api/v1/clients/{client_id}/narrative/clarifications",
                json=payload,
            )
            assert rejected.status_code == expected_status, rejected.text

        first_answer = "核心不是一次性交付，而是三年持续陪伴。"
        accepted = _clarify(client, client_id, answer=first_answer)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "pending"
        assert accepted.json()["answer"] == first_answer

        still_empty = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert still_empty.status_code == 200, still_empty.text
        assert still_empty.json()["generator"] == "stub_empty_not_generated"

        generated = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "manual", "force": True},
        )
        assert generated.status_code == 200, generated.text
        first_record = generated.json()
        assert first_record["rev"] == 1
        assert first_record["generator"] == "backend_local_ai"
        assert first_answer in first_record["dimensions"][0]["narrative"]
        assert captures == [
            {
                "pending": [
                    {
                        "dimension": "essence",
                        "answer": first_answer,
                        "answeredBy": captures[0]["pending"][0]["answeredBy"],
                        "answeredAt": captures[0]["pending"][0]["answeredAt"],
                    }
                ],
                "applied": [],
            }
        ]

        after_generation = client.get(
            f"/api/v1/clients/{client_id}/narrative/clarifications"
        )
        assert after_generation.status_code == 200, after_generation.text
        first_clarification = after_generation.json()["clarifications"][0]
        assert first_clarification["status"] == "applied"
        assert first_clarification["resultedInRev"] == 1

        authorized = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert authorized.status_code == 200, authorized.text
        assert authorized.json()["rev"] == 1

        second_answer = "服务对象还包括一线教师与校长。"
        second = _clarify(
            client,
            client_id,
            answer=second_answer,
            dimension="people",
            based_on_rev=1,
        )
        assert second.status_code == 200, second.text

        # 新输入会令旧投影失效，但绝不泄露旧 record_json；前台现在有独立的
        # “用当前资料重新生成”出口，不会再卡死。
        stale = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert stale.status_code == 409, stale.text
        assert first_answer not in stale.text

        regenerated = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "manual", "force": True},
        )
        assert regenerated.status_code == 200, regenerated.text
        assert regenerated.json()["rev"] == 2
        assert second_answer in regenerated.text
        assert captures[-1]["pending"][0]["answer"] == second_answer
        assert captures[-1]["applied"][0]["answer"] == first_answer

        final_clarifications = client.get(
            f"/api/v1/clients/{client_id}/narrative/clarifications"
        ).json()["clarifications"]
        assert len(final_clarifications) == 2
        assert {item["status"] for item in final_clarifications} == {"applied"}
        assert {item["resultedInRev"] for item in final_clarifications} == {1, 2}

    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as restarted:
        restored = restarted.get(f"/api/v1/clients/{client_id}/narrative")
        assert restored.status_code == 200, restored.text
        assert restored.json()["rev"] == 2
        restored_clarifications = restarted.get(
            f"/api/v1/clients/{client_id}/narrative/clarifications"
        )
        assert restored_clarifications.status_code == 200
        assert len(restored_clarifications.json()["clarifications"]) == 2


def test_concurrent_local_clarifications_are_not_lost(
    tmp_path: Path,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        client_id = _create_client(client, "concurrent")
        answers = [f"并发澄清-{index:02d}" for index in range(16)]

        def _submit(answer: str) -> tuple[int, str]:
            response = _clarify(client, client_id, answer=answer)
            return response.status_code, response.text

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(_submit, answers))

        assert [status for status, _ in results] == [200] * len(answers)
        listed = client.get(
            f"/api/v1/clients/{client_id}/narrative/clarifications"
        )
        assert listed.status_code == 200, listed.text
        records = listed.json()["clarifications"]
        assert len(records) == len(answers)
        assert {item["answer"] for item in records} == set(answers)
        assert len({item["id"] for item in records}) == len(answers)


def test_narrative_routes_reject_cross_workspace_client_ids(
    tmp_path: Path,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        first_workspace = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "故事网隔离组织 A",
                "cloudApiUrl": "https://narrative-scope-a.example.test",
            },
        )
        assert first_workspace.status_code == 200, first_workspace.text
        first_sandbox = str(first_workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            first_sandbox,
            organization_id="org-narrative-scope-a",
            online=False,
        )
        foreign_client_id = _create_client(client, "foreign")

        second_workspace = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "故事网隔离组织 B",
                "cloudApiUrl": "https://narrative-scope-b.example.test",
            },
        )
        assert second_workspace.status_code == 200, second_workspace.text
        organization_sandbox = str(second_workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            organization_sandbox,
            organization_id="org-narrative-scope-b",
            online=False,
        )

        for method, path, body in (
            (
                "GET",
                f"/api/v1/clients/{foreign_client_id}/narrative",
                None,
            ),
            (
                "GET",
                f"/api/v1/clients/{foreign_client_id}/narrative/clarifications",
                None,
            ),
            (
                "POST",
                f"/api/v1/clients/{foreign_client_id}/narrative/clarifications",
                {"dimension": "essence", "answer": "不得串入"},
            ),
            (
                "POST",
                f"/api/v1/clients/{foreign_client_id}/narrative/regenerate",
                {"trigger": "manual", "force": True},
            ),
        ):
            response = client.request(method, path, json=body)
            assert response.status_code == 404, response.text
            assert "不得串入" not in response.text

        activate_sandbox(client.app.state.app_state.db, first_sandbox)
        local_records = client.get(
            f"/api/v1/clients/{foreign_client_id}/narrative/clarifications"
        )
        assert local_records.status_code == 200
        assert local_records.json()["clarifications"] == []


def test_organization_chain_syncs_exact_cloud_clarification_and_fails_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    captures: list[dict[str, Any]] = []
    _install_model(monkeypatch, captures)
    cloud_records: list[dict[str, Any]] = []
    calls: list[tuple[str, str]] = []
    fail_clarification_reads = False

    def _cloud(
        method: str,
        url: str,
        **_kwargs,
    ):
        nonlocal fail_clarification_reads
        path = "/" + url.split("/", 3)[3]
        json_body = _kwargs.get("json")
        calls.append((method, path))
        if path.endswith("/narrative/clarifications") and method == "GET":
            if fail_clarification_reads:
                return app_main.httpx.Response(
                    502,
                    json={"detail": "cloud unavailable"},
                )
            return app_main.httpx.Response(
                200,
                json={"clarifications": list(cloud_records)},
            )
        if path.endswith("/narrative/clarifications") and method == "POST":
            record = {
                "id": f"cloud-clarification-{len(cloud_records) + 1}",
                "clientId": path.split("/")[4],
                "basedOnRev": int((json_body or {}).get("basedOnRev") or 0),
                "dimension": str((json_body or {}).get("dimension") or ""),
                "question": str((json_body or {}).get("question") or ""),
                "askedBy": "user",
                "answer": str((json_body or {}).get("answer") or ""),
                "answeredByUserId": "cloud-user",
                "answeredByDisplayName": "云端成员",
                "answeredAt": "2026-07-24T01:00:00+00:00",
                "resultedInRev": None,
                "status": "pending",
            }
            cloud_records.append(record)
            return app_main.httpx.Response(200, json=record)
        if path.endswith("/narrative/ingest") and method == "POST":
            for item in cloud_records:
                if item["status"] == "pending":
                    item["status"] = "applied"
                    item["resultedInRev"] = 7
            return app_main.httpx.Response(200, json={
                "id": "cloud-narrative-7",
                "clientId": path.split("/")[4],
                "clientName": "云端故事网客户",
                "rev": 7,
                "generator": (json_body or {}).get("generator"),
                "generatedAt": "2026-07-24T01:01:00+00:00",
                "modelName": (json_body or {}).get("modelName"),
                "dimensions": [
                    {"dimension": key, **value}
                    for key, value in ((json_body or {}).get("dimensions") or {}).items()
                ],
                "overallConfidence": (json_body or {}).get(
                    "overallConfidence", 0
                ),
                "openClarificationsCount": 0,
                "dataLayerGaps": [],
                "contributors": [],
                "updatedAt": "2026-07-24T01:01:00+00:00",
            })
        raise AssertionError(f"unexpected cloud call: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", _cloud)

    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        workspace = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "故事网云闭环组织",
                "cloudApiUrl": "https://narrative-cloud.example.test",
            },
        )
        assert workspace.status_code == 200, workspace.text
        sandbox_id = str(workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org-narrative-cloud",
            user_id="cloud-user",
            full_name="云端成员",
            online=True,
        )
        client_id = _create_client(client, "cloud")

        answer = "云端澄清必须在模型调用前同步并完整封印。"
        accepted = _clarify(client, client_id, answer=answer)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["id"] == "cloud-clarification-1"

        generated = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "manual", "force": True},
        )
        assert generated.status_code == 200, generated.text
        assert generated.json()["rev"] == 7
        assert captures[-1]["pending"][0]["answer"] == answer
        assert calls[-2][0:1] == ("GET",)
        assert calls[-1][0:1] == ("POST",)

        model_call_count = len(captures)
        fail_clarification_reads = True
        failed = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "manual", "force": True},
        )
        assert failed.status_code == 502, failed.text
        assert len(captures) == model_call_count

        # 云端澄清真源不可读时，不拿过期缓存悄悄重生；上一版已授权故事网仍在。
        preserved = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert preserved.status_code == 200, preserved.text
        assert preserved.json()["rev"] == 7


def test_read_only_organization_chain_generates_local_mirror_without_cloud_write(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_READ_ONLY_CLOUD_SESSION", "1")
    captures: list[dict[str, Any]] = []
    _install_model(monkeypatch, captures)
    cloud_calls: list[tuple[str, str]] = []

    def _cloud(method: str, url: str, **_kwargs):
        path = "/" + url.split("/", 3)[3]
        cloud_calls.append((method, path))
        if method == "GET" and path.endswith("/narrative"):
            return app_main.httpx.Response(
                404,
                json={"detail": "Client not found"},
            )
        if method == "GET" and path.endswith("/narrative/clarifications"):
            return app_main.httpx.Response(
                404,
                json={"detail": "Client not found"},
            )
        raise AssertionError(f"read-only test leaked cloud write: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", _cloud)
    data_dir = tmp_path / "data"

    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as client:
        workspace = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "故事网只读组织",
                "cloudApiUrl": "https://narrative-read-only.example.test",
            },
        )
        assert workspace.status_code == 200, workspace.text
        sandbox_id = str(workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org-narrative-read-only",
            user_id="read-only-user",
            full_name="只读测试成员",
            online=True,
        )
        client_id = _create_client(client, "read-only")

        first_open = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert first_open.status_code == 200, first_open.text
        assert first_open.json()["generator"] == "stub_empty_not_generated"
        assert len(first_open.json()["dimensions"]) == 6

        clarification = _clarify(
            client,
            client_id,
            answer="只读组织的合成澄清只进入工作区本地待同步镜像。",
        )
        assert clarification.status_code == 200, clarification.text
        assert clarification.json()["id"].startswith("local_nclar_")
        listed = client.get(
            f"/api/v1/clients/{client_id}/narrative/clarifications"
        )
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()["clarifications"]] == [
            clarification.json()["id"]
        ]

        generated = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "manual", "force": True},
        )
        assert generated.status_code == 200, generated.text
        record = generated.json()
        assert record["rev"] == 1
        assert record["generator"] == "backend_local_ai"
        assert "read_only_cloud_session" in record["_cloudIngestError"]
        assert len(record["dimensions"]) == 6
        assert len(captures) == 1
        assert captures[0]["pending"][0]["answer"] == clarification.json()["answer"]
        assert not any(method not in {"GET", "HEAD", "OPTIONS"} for method, _ in cloud_calls)

        mirror = client.app.state.app_state.db.fetchone(
            """
            SELECT source, rev
            FROM client_narrative_local_mirror
            WHERE client_id = ?
            """,
            (client_id,),
        )
        assert mirror is not None
        assert str(mirror["source"]) == "local-only"
        assert int(mirror["rev"]) == 1

    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as restarted:
        restored = restarted.get(f"/api/v1/clients/{client_id}/narrative")
        assert restored.status_code == 200, restored.text
        assert restored.json()["rev"] == 1
        assert restored.json()["generator"] == "backend_local_ai"
