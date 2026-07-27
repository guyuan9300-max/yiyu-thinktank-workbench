from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import app.services.company_brain_qa as company_brain_qa
from app.services.analysis_center import list_judgment_versions
from app.services.company_brain_context_builder import build_company_brain_context
from app.services.data_center_access import DataCenterAccessContext
from app.services.knowledge_v2 import (
    _retrieve_atomic_facts_for_prompt,
    materialize_workspace_native_documents,
)
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.project_portrait_builder import build_portrait
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from app.services.story_card_generator import generate_story_card
from tests.test_source_atomicity_repairs import _insert_judgment
from tests.test_source_registry_fail_closed_gate import NOW, _client, _db


OLD_READER_TOKEN = "霜刃塔旧判断事实"
CURRENT_READER_TOKEN = "青岚塔当前判断事实"


def _seed_revoked_and_current_judgment_facts(tmp_path: Path):
    """Leave both projections physically active; business authority must decide."""

    db = _db(tmp_path)
    _client(db)
    # Isolate judgment authority from SQLite's NULL-vs-empty local-org
    # representation.  The separate local-sandbox contract owns that concern.
    db.execute(
        "UPDATE sandboxes SET organization_id='' WHERE id=?",
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    _insert_judgment(
        db,
        judgment_id="judgment_f03_reader_old",
        summary=f"{OLD_READER_TOKEN}：旧路线仍应继续。",
    )
    _insert_judgment(
        db,
        judgment_id="judgment_f03_reader_current",
        summary=f"{CURRENT_READER_TOKEN}：当前路线已经生效。",
    )
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")

    projections = {
        str(row["origin_id"]): str(row["v2_document_id"])
        for row in db.fetchall(
            """
            SELECT d.origin_id, vd.id AS v2_document_id
              FROM documents d
              JOIN v2_documents vd
                ON vd.document_id=d.id AND vd.client_id=d.client_id
             WHERE d.client_id='client_a'
               AND d.origin_id IN (
                   'judgment_f03_reader_old',
                   'judgment_f03_reader_current'
               )
            """
        )
    }
    assert set(projections) == {
        "judgment_f03_reader_old",
        "judgment_f03_reader_current",
    }
    # The narrative collector is a shared-output reader, so make both physical
    # projections equally eligible project-public records.  Revocation must be
    # the only difference between the old and current facts.
    for v2_document_id in projections.values():
        db.execute(
            "UPDATE v2_documents SET owner_user_id='test_local_operator' WHERE id=?",
            (v2_document_id,),
        )
        db.execute(
            """
            UPDATE documents
               SET owner_user_id='test_local_operator'
             WHERE id=(SELECT document_id FROM v2_documents WHERE id=?)
            """,
            (v2_document_id,),
        )
        db.execute(
            """
            UPDATE source_registry
               SET source_owner='test_local_operator', user_id='test_local_operator'
             WHERE raw_reference=?
            """,
            (v2_document_id,),
        )
    for fact_id, token, text, judgment_id in (
        (
            "fact_f03_reader_old",
            OLD_READER_TOKEN,
            f"{OLD_READER_TOKEN}：旧路线仍应继续。",
            "judgment_f03_reader_old",
        ),
        (
            "fact_f03_reader_current",
            CURRENT_READER_TOKEN,
            f"{CURRENT_READER_TOKEN}：当前路线已经生效。",
            "judgment_f03_reader_current",
        ),
    ):
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, source_v2_document_id, evidence_text, verification_status,
                status, created_at, updated_at
            ) VALUES(?, 'client_a', ?, '当前结论', ?, ?, 0.95, ?, ?, 'verified',
                     'active', ?, ?)
            """,
            (
                fact_id,
                token,
                text,
                text,
                projections[judgment_id],
                text,
                NOW,
                NOW,
            ),
        )

    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='judgment_f03_reader_current',
               status='superseded', updated_at=?
         WHERE id='judgment_f03_reader_old' AND client_id='client_a'
        """,
        ("2026-07-20T02:00:00+00:00",),
    )

    # Deliberately preserve the asynchronous retirement window.
    old_v2_id = projections["judgment_f03_reader_old"]
    assert db.fetchone(
        "SELECT lifecycle_status FROM v2_documents WHERE id=?", (old_v2_id,)
    )["lifecycle_status"] == "active"
    assert db.fetchone(
        "SELECT status FROM source_registry WHERE raw_reference=?", (old_v2_id,)
    )["status"] == "active"
    return db


def _assert_only_current_token(text: str) -> None:
    assert OLD_READER_TOKEN not in text
    assert CURRENT_READER_TOKEN in text


def test_unverified_ai_candidate_never_becomes_knowledge_prompt_context(
    tmp_path: Path,
) -> None:
    db = _seed_revoked_and_current_judgment_facts(tmp_path)
    current_projection = db.fetchone(
        """
        SELECT source_v2_document_id
          FROM atomic_facts
         WHERE id='fact_f03_reader_current'
        """
    )
    assert current_projection is not None
    candidate_token = "星火塔AI高置信候选不得成为客户本质"
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, evidence_text, verification_status,
            status, created_at, updated_at
        ) VALUES(
            'fact_f03_ai_candidate', 'client_a', ?, '未经核验推断', ?, ?, 0.999,
            ?, ?, 'unverified', 'active', ?, ?
        )
        """,
        (
            candidate_token,
            candidate_token,
            candidate_token,
            str(current_projection["source_v2_document_id"]),
            candidate_token,
            NOW,
            NOW,
        ),
    )
    owner = db.fetchone(
        """
        SELECT owner_user_id
          FROM v2_documents
         WHERE id=?
        """,
        (str(current_projection["source_v2_document_id"]),),
    )
    result = _retrieve_atomic_facts_for_prompt(
        db,
        "client_a",
        candidate_token,
        [candidate_token],
        access_context=DataCenterAccessContext(
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="",
            viewer_user_id=str(owner["owner_user_id"] if owner else "test_local_operator"),
            role="admin",
        ),
    )

    assert result == {"text": "", "count": 0}
    assert db.fetchone(
        "SELECT verification_status FROM atomic_facts WHERE id='fact_f03_ai_candidate'"
    )["verification_status"] == "unverified"


def test_f03_invalidated_direct_judgment_never_reaches_generation_readers(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    _insert_judgment(
        db,
        judgment_id="judgment_f03_direct_old",
        summary="玄铁门旧判断不得再进入生成上下文。",
    )
    _insert_judgment(
        db,
        judgment_id="judgment_f03_direct_new",
        summary="玄铁门新判断已经替代旧判断。",
    )
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='judgment_f03_direct_new', status='superseded', updated_at=?
         WHERE id='judgment_f03_direct_old' AND client_id='client_a'
        """,
        ("2026-07-20T02:00:00+00:00",),
    )

    rows = list_judgment_versions(db, "client_a", limit=20)

    assert "judgment_f03_direct_old" not in {
        str(getattr(row, "id", "")) for row in rows
    }
    assert "judgment_f03_direct_new" in {
        str(getattr(row, "id", "")) for row in rows
    }


def test_f03_invalidated_judgment_fact_never_reaches_ordinary_generation_context(
    tmp_path: Path,
) -> None:
    """The business authority must win before asynchronous projection retirement."""

    db = _db(tmp_path)
    _client(db)
    token = "苍穹塔反对组暗号"
    old_text = f"{token}必须暂停，这是已经失效的旧判断。"
    _insert_judgment(db, judgment_id="judgment_f03_v1", summary=old_text)
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")

    projection = db.fetchone(
        """
        SELECT vd.id AS v2_document_id, sr.source_id
          FROM documents d
          JOIN v2_documents vd ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN source_registry sr ON sr.client_id=vd.client_id AND sr.raw_reference=vd.id
         WHERE d.client_id='client_a' AND d.origin_id='judgment_f03_v1'
           AND sr.status='active'
        """
    )
    assert projection is not None
    v2_document_id = str(projection["v2_document_id"])
    source_id = str(projection["source_id"])
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, evidence_text, verification_status,
            status, created_at, updated_at
        ) VALUES(
            'fact_f03_judgment', 'client_a', ?, '当前结论', ?, ?,
            0.95, ?, ?, 'verified', 'active', ?, ?
        )
        """,
        (token, old_text, old_text, v2_document_id, old_text, NOW, NOW),
    )

    before = build_company_brain_context(
        db,
        client_id="client_a",
        keywords=[token],
        include={"facts": True},
    )
    assert {str(row["id"]) for row in before.authoritative_facts} == {
        "fact_f03_judgment"
    }

    _insert_judgment(
        db,
        judgment_id="judgment_f03_v2",
        summary="苍穹塔替代判断已经生效。",
    )
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='judgment_f03_v2', status='superseded', updated_at=?
         WHERE id='judgment_f03_v1' AND client_id='client_a'
        """,
        ("2026-07-20T02:00:00+00:00",),
    )

    # Simulate the real asynchronous retirement window: physical projections
    # are still active, so only the shared read-time business-authority gate can
    # prevent the old fact from entering an ordinary model context.
    assert db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (source_id,)
    )["status"] == "active"
    assert db.fetchone(
        "SELECT lifecycle_status FROM v2_documents WHERE id=?", (v2_document_id,)
    )["lifecycle_status"] == "active"

    after = build_company_brain_context(
        db,
        client_id="client_a",
        keywords=[token],
        include={"facts": True},
    )
    assert all(
        str(row["id"]) != "fact_f03_judgment"
        for row in (*after.authoritative_facts, *after.candidate_facts)
    )


def test_f03_company_brain_qa_excludes_revoked_fact_but_keeps_current_fact(
    tmp_path: Path,
    monkeypatch,
) -> None:
    db = _seed_revoked_and_current_judgment_facts(tmp_path)

    def echo_model_visible_tokens(prompt: str, timeout: float = 120.0) -> str:
        del timeout
        return "；".join(
            token for token in (OLD_READER_TOKEN, CURRENT_READER_TOKEN) if token in prompt
        )

    monkeypatch.setattr(company_brain_qa, "_call_ollama", echo_model_visible_tokens)
    result = company_brain_qa.answer_question(
        db,
        client_id="client_a",
        question="请给出当前有效判断",
        query_keywords=[],
    )

    _assert_only_current_token(result.answer)


def test_f03_story_card_excludes_revoked_fact_but_keeps_current_fact(
    tmp_path: Path,
) -> None:
    db = _seed_revoked_and_current_judgment_facts(tmp_path)

    story = generate_story_card(db, "client_a")

    _assert_only_current_token(story)


def test_f03_project_portrait_excludes_revoked_fact_but_keeps_current_fact(
    tmp_path: Path,
) -> None:
    db = _seed_revoked_and_current_judgment_facts(tmp_path)

    class EchoPortraitAi:
        def get_health(self):
            return SimpleNamespace(ready=True, detail="")

        def _qwen_generate(self, prompt: str, *_args, **_kwargs):
            risks = [
                {
                    "title": token,
                    "description": f"模型输入包含{token}",
                    "severity": "low",
                    "related_terms": [],
                }
                for token in (OLD_READER_TOKEN, CURRENT_READER_TOKEN)
                if token in prompt
            ]
            return {"relations": [], "risk_signals": risks, "commitments": []}

    result = build_portrait(db, EchoPortraitAi(), "client_a")  # type: ignore[arg-type]
    assert result["status"] == "ok"
    generated = "\n".join(
        str(row["title"])
        for row in db.fetchall(
            "SELECT title FROM risk_signals WHERE client_id='client_a' AND source_type='ai_inferred'"
        )
    )
    _assert_only_current_token(generated)


def test_f03_narrative_bundle_excludes_revoked_fact_but_keeps_current_fact(
    tmp_path: Path,
) -> None:
    db = _seed_revoked_and_current_judgment_facts(tmp_path)
    owner_row = db.fetchone(
        """
        SELECT owner_user_id
          FROM v2_documents
         WHERE client_id='client_a' AND owner_user_id != ''
         LIMIT 1
        """
    )
    owner_user_id = str(owner_row["owner_user_id"] if owner_row else "test_local_operator")
    access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        viewer_user_id=owner_user_id,
        role="admin",
    )

    bundle = collect_client_fact_bundle(
        db,
        "client_a",
        viewer_user_id=owner_user_id,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        access_context=access,
    )
    rendered_facts = "\n".join(
        f"{fact.subject} {fact.attribute} {fact.value}"
        for facts in bundle.atomic_facts_by_attribute.values()
        for fact in facts
    )

    _assert_only_current_token(rendered_facts)
