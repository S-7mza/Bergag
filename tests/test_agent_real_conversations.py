"""Permanent regression tests built from the 3 real Moroccan Darija user conversations."""

from datetime import datetime, timezone
from pathlib import Path
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.engine.agent.dialect import STYLE_DARIJA_LATIN, has_script_mix_violation
from src.engine.agent.gate import detect_deliverable_intent, detect_script_and_language_hint, run_gate
from src.engine.agent.orchestrator import run_agent_turn
from src.models import AgentThread, Base, Buyer, DBUser, Tenant, Tender


class _SyncAsAsyncSession:
    def __init__(self, s: Session):
        self._s = s

    async def execute(self, stmt):
        return self._s.execute(stmt)

    def add(self, obj):
        self._s.add(obj)

    def add_all(self, objs):
        self._s.add_all(objs)

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()


def _make_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, _SyncAsAsyncSession(Session(engine))


def test_real_three_questions_language_and_deliverable_detection():
    q1 = "chnou les documents li talbin ?"
    q2 = "chno khassni ndfa3 f had l'offre bach nakhoudha ?"
    q3 = "bghit daba bdc m9ad w kamel w 3amer, fichier excel li nsifeto lihom"

    assert detect_script_and_language_hint(q1) == ("darija", "latin")
    assert detect_script_and_language_hint(q2) == ("darija", "latin")
    assert detect_script_and_language_hint(q3) == ("darija", "latin")

    assert detect_deliverable_intent(q1) is False
    assert detect_deliverable_intent(q2) is False
    assert detect_deliverable_intent(q3) is True

    # Style prompt forbids artificial calques & mixed-script mistakes
    assert "mamgourich" in STYLE_DARIJA_LATIN
    assert "Pure Latin script ONLY" in STYLE_DARIJA_LATIN
    assert has_script_mix_violation("fihaش bezzaf", "darija", "latin") == "unexpected_arabic_in_latin_darija"
    assert has_script_mix_violation("nوجدوهom", "darija", "latin") == "unexpected_arabic_in_latin_darija"


@pytest.mark.asyncio
async def test_q3_excel_request_overrides_to_doc_generate_and_preloads_real_downloads():
    engine, session = _make_session()
    try:
        tenant = Tenant(
            id=uuid.UUID("ffffffff-1111-2222-3333-000000000001"),
            slug="casa-co",
            company_name="Casa Tech",
            company_details={"city": "Casablanca"},
        )
        user = DBUser(
            id=uuid.uuid4(),
            email="u@casatech.ma",
            username="u_casa",
            password_hash="h",
            full_name="Hamza",
            role="analyst",
            tenant_id=tenant.id,
        )
        buyer = Buyer(id=uuid.uuid4(), slug="org-hik", official_name="Organisme Test")
        tender = Tender(
            portal_id=550099,
            source_type="bdc",
            reference="057/2026",
            compound_natural_key="org-hik:0572026:2026",
            buyer_id=buyer.id,
            title="Écran interactif 75 pouces 4K Hikvision DS-D5B75RB/FP",
            main_category="Fournitures",
            published_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
            deadline_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
            status="active",
        )
        session.add_all([tenant, user, buyer, tender])
        await session.flush()

        thread = AgentThread(tenant_id=tenant.id, user_id=user.id, portal_id=550099)
        session.add(thread)
        await session.commit()

        # Even if Tier 1 mistakenly labels Q3 as `offer_qa`, deliverable guard promotes it to `doc_generate`!
        async def _misclassified(_s, _p):
            return {"scope": "in", "intent": "offer_qa", "language": "darija", "script": "latin", "confidence": 0.9}

        captured = []

        async def _llm(**kwargs):
            captured.append((kwargs["system_prompt"], kwargs["messages"][-1]["content"]))
            return {
                "text": "Hada le fichier Excel brouillon: [Devis Excel](/api/dossier/550099/preparer/download/devis_xlsx)",
                "model": "gemini-3.5-flash-lite",
                "input_tokens": 200,
                "output_tokens": 40,
            }

        res = await run_agent_turn(
            session,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="bghit daba bdc m9ad w kamel w 3amer, fichier excel li nsifeto lihom",
            classifier_fn=_misclassified,
            llm_fn=_llm,
        )
        assert res["gate"]["intent"] == "doc_generate"
        assert "get_available_deliverables" in res["tools_exposed"]
        assert "DOWNLOADABLE_DELIVERABLES:" not in captured[0][0]
        assert "DOWNLOADABLE_DELIVERABLES:" in captured[0][1]
        assert "/api/dossier/550099/preparer/download/devis_pdf" in captured[0][1]
        assert "/api/dossier/550099/preparer/download/devis_xlsx" in captured[0][1]
        assert "NEVER promise to generate/send a file 'tomorrow'" in captured[0][0]
        assert "research_product_price" in captured[0][0]
        assert "do NOT lecture the user to complete their company profile" in captured[0][0]
        assert any(c["source_ref"] == "deliverables:550099" for c in res["citations"])
    finally:
        engine.dispose()


def test_frontend_markdown_supports_headings_links_downloads_and_loop_guard():
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert "isSafeHref" in js
    assert "_APPROVED_EXT_HOSTS" in js
    assert "preparer\\/download\\/" in js
    assert "<h${lvl}" in js
    assert "<blockquote" in js
    assert "if (i === startIdx)" in js
    assert "overflow-x-auto" in js
