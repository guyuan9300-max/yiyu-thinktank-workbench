from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.bot_members import create_ai_task_plan, create_bot_member


def _open(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)


def _operator_id(api: TestClient) -> str:
    row = api.app.state.app_state.db.fetchone(
        "SELECT id FROM operators ORDER BY created_at ASC LIMIT 1"
    )
    assert row
    return str(row["id"])


def _create_bot(api: TestClient, *, organization_id: str = "") -> dict:
    operator_id = _operator_id(api)
    return create_bot_member(
        api.app.state.app_state.db,
        display_name=f"审批机器人-{organization_id or 'local'}",
        organization_id=organization_id,
        created_by_user_id=operator_id,
        report_to_creator=True,
        report_to_department_lead=False,
        report_to_ceo=False,
    )


def _create_plan(api: TestClient, bot_id: str, title: str) -> dict:
    operator_id = _operator_id(api)
    response = api.post(
        f"/api/v1/org/bots/{bot_id}/task-plans",
        headers={"X-Actor-Type": "human", "X-Actor-Id": operator_id},
        json={
            "plan_title": title,
            "plan_text": f"{title} 的合成执行说明",
            "approval_required": True,
            "human_initiator_id": operator_id,
            "steps": [],
            "expected_outputs": [],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _decide(
    api: TestClient,
    plan_id: str,
    decision: str,
    *,
    actor_id: str | None = None,
    feedback: str = "",
):
    operator_id = actor_id or _operator_id(api)
    return api.post(
        f"/api/v1/org/bots/task-plans/{plan_id}/decide",
        headers={"X-Actor-Id": operator_id},
        json={
            "decision": decision,
            "decided_by": operator_id,
            "feedback": feedback,
        },
    )


def test_approval_three_decisions_keep_plan_and_queue_consistent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    execution_calls: list[str] = []
    monkeypatch.setattr(
        "app.services.plan_executor.execute_plan",
        lambda plan_id, _db: execution_calls.append(plan_id),
    )
    with _open(tmp_path) as api:
        db = api.app.state.app_state.db
        bot = _create_bot(api)
        bot_id = str(bot["id"])
        revise = _create_plan(api, bot_id, "要求重写计划")
        reject = _create_plan(api, bot_id, "驳回计划")
        approve = _create_plan(api, bot_id, "批准计划")

        revised = _decide(
            api,
            str(revise["ai_task_plan_id"]),
            "revise",
            feedback="请补充输入来源后重写",
        )
        assert revised.status_code == 200, revised.text
        assert revised.json()["status"] == "needs_revision"
        assert revised.json()["decision_applied"] is True
        revised_row = db.fetchone(
            "SELECT status, supervisor_feedback, approval_id FROM ai_task_plans WHERE id = ?",
            (str(revise["ai_task_plan_id"]),),
        )
        assert revised_row
        assert str(revised_row["status"]) == "needs_revision"
        assert str(revised_row["supervisor_feedback"]) == "请补充输入来源后重写"
        assert (
            db.scalar(
                "SELECT COUNT(*) FROM approval_queue WHERE id = ? AND status = 'pending'",
                (str(revised_row["approval_id"]),),
            )
            == 1
        )

        rejected = _decide(
            api,
            str(reject["ai_task_plan_id"]),
            "reject",
            feedback="当前不应执行",
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "rejected"
        assert rejected.json()["decision_applied"] is True
        assert (
            db.scalar(
                """
                SELECT COUNT(*) FROM approval_queue q
                JOIN ai_task_plans p ON p.approval_id = q.id
                WHERE p.id = ? AND p.status = 'rejected' AND q.status = 'rejected'
                """,
                (str(reject["ai_task_plan_id"]),),
            )
            == 1
        )

        approved = _decide(api, str(approve["ai_task_plan_id"]), "approve")
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert approved.json()["decision_applied"] is True
        assert execution_calls == [str(approve["ai_task_plan_id"])]
        assert (
            db.scalar(
                """
                SELECT COUNT(*) FROM approval_queue q
                JOIN ai_task_plans p ON p.approval_id = q.id
                WHERE p.id = ? AND p.status = 'approved' AND q.status = 'approved'
                """,
                (str(approve["ai_task_plan_id"]),),
            )
            == 1
        )

        replay = _decide(api, str(approve["ai_task_plan_id"]), "approve")
        assert replay.status_code == 200, replay.text
        assert replay.json()["decision_applied"] is False
        assert execution_calls == [str(approve["ai_task_plan_id"])]
        conflict = _decide(api, str(approve["ai_task_plan_id"]), "reject")
        assert conflict.status_code == 409, conflict.text


def test_approval_is_identity_and_organization_scoped(tmp_path: Path) -> None:
    with _open(tmp_path) as api:
        db = api.app.state.app_state.db
        local_bot = _create_bot(api)
        pending = _create_plan(api, str(local_bot["id"]), "身份守门计划")
        plan_id = str(pending["ai_task_plan_id"])

        wrong_actor = _decide(
            api,
            plan_id,
            "reject",
            actor_id="user_not_current",
        )
        assert wrong_actor.status_code == 403, wrong_actor.text
        assert db.scalar(
            "SELECT COUNT(*) FROM ai_task_plans WHERE id = ? AND status = 'pending_approval'",
            (plan_id,),
        ) == 1

        other_bot = _create_bot(api, organization_id="org_other")
        other_plan = db.run_in_transaction(
            lambda _conn: create_ai_task_plan(
                db,
                bot_member_id=str(other_bot["id"]),
                plan_title="跨组织不可见计划",
                human_initiator_id=_operator_id(api),
            ),
            mode="IMMEDIATE",
        )
        other_plan_id = str(other_plan["ai_task_plan_id"])
        assert api.get(
            f"/api/v1/org/bots/{other_bot['id']}/task-plans"
        ).status_code == 404
        assert api.get(
            f"/api/v1/org/bots/task-plans/{other_plan_id}/progress"
        ).status_code == 404
        assert _decide(api, other_plan_id, "reject").status_code == 404


def test_approval_audit_failure_rolls_back_plan_and_queue(
    tmp_path: Path,
) -> None:
    with _open(tmp_path) as api:
        db = api.app.state.app_state.db
        bot = _create_bot(api)
        pending = _create_plan(api, str(bot["id"]), "事务回滚计划")
        plan_id = str(pending["ai_task_plan_id"])
        approval_id = str(pending["approval_id"])
        db.execute(
            """
            CREATE TRIGGER reject_approval_terminal_update
            BEFORE UPDATE OF status ON approval_queue
            WHEN OLD.id = NEW.id AND OLD.id = '""" + approval_id + """'
                 AND NEW.status != 'pending'
            BEGIN
                SELECT RAISE(ABORT, 'injected approval queue failure');
            END
            """
        )

        response = _decide(api, plan_id, "reject")
        assert response.status_code == 500, response.text
        assert db.scalar(
            "SELECT COUNT(*) FROM ai_task_plans WHERE id = ? AND status = 'pending_approval'",
            (plan_id,),
        ) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM approval_queue WHERE id = ? AND status = 'pending'",
            (approval_id,),
        ) == 1


def test_concurrent_same_decision_executes_once(tmp_path: Path, monkeypatch) -> None:
    execution_calls: list[str] = []
    monkeypatch.setattr(
        "app.services.plan_executor.execute_plan",
        lambda plan_id, _db: execution_calls.append(plan_id),
    )
    with _open(tmp_path) as api:
        bot = _create_bot(api)
        pending = _create_plan(api, str(bot["id"]), "并发批准一次计划")
        plan_id = str(pending["ai_task_plan_id"])

        with ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(
                pool.map(
                    lambda _index: _decide(api, plan_id, "approve"),
                    range(5),
                )
            )
        assert [response.status_code for response in responses] == [200] * 5
        assert sum(bool(response.json()["decision_applied"]) for response in responses) == 1
        assert execution_calls == [plan_id]
