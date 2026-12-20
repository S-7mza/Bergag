"""Offline tests for the deterministic analysis-completion opening brief in Moustashar AI."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.engine.agent.analysis_bridge import (
    build_analysis_opening_brief,
    classify_offer_scope,
    ensure_analysis_opening_message,
)
from src.models import (
    AgentCitation,
    AgentMessage,
    AgentThread,
    AiAnalysisRun,
    Base,
    Buyer,
    DBUser,
    Tenant,
    Tender,
)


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


def test_classify_offer_scope_product_service_mixed():
    assert classify_offer_scope(main_category="Fournitures", title="Achat de papier A4 et toner")["code"] == "PRODUCT"
    assert classify_offer_scope(main_category="Services", title="Maintenance préventive et audit sécurité")["code"] == "SERVICE"
    assert classify_offer_scope(
        main_category="Fournitures",
        title="Acquisition serveurs avec installation et formation",
        line_designations=["Serveur rack", "Déploiement et support 12 mois"],
    )["code"] == "MIXED"
    assert classify_offer_scope(main_category="", title="Lot divers X1")["code"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_ensure_analysis_opening_message_idempotent_and_updates_on_new_run():
    engine, session = _make_session()
    try:
        tenant = Tenant(id=uuid.UUID("eeeeeeee-1111-2222-3333-ffffffffffff"), slug="t-ob", company_name="Brief Co")
        user = DBUser(
            id=uuid.uuid4(),
            email="ob@brief.ma",
            username="ob_user",
            password_hash="h",
            full_name="Youssef",
            role="analyst",
            tenant_id=tenant.id,
        )
        buyer = Buyer(id=uuid.uuid4(), slug="chu-ob", official_name="CHU Rabat")
        tender = Tender(
            portal_id=660011,
            source_type="ao",
            reference="22/2026/CHU",
            compound_natural_key="chu-ob:222026:2026",
            buyer_id=buyer.id,
            title="Acquisition d'équipements réseau avec installation et maintenance",
            main_category="Fournitures",
            published_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            deadline_at=datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
            status="active",
        )
        session.add_all([tenant, user, buyer, tender])
        await session.flush()

        thread = AgentThread(tenant_id=tenant.id, user_id=user.id, portal_id=660011)
        session.add(thread)
        await session.flush()

        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
        run1 = AiAnalysisRun(
            tenant_id=tenant.id,
            portal_id=660011,
            source_type="ao",
            model="gemini-3.5-flash-lite",
            status="ok",
            schema_version="3.0",
            created_at=t0,
            result_json={
                "meta": {"data_completeness": "MEDIUM"},
                "opportunity": {
                    "title": tender.title,
                    "buyer": "CHU Rabat",
                    "reference": "22/2026/CHU",
                    "delivery_location": "Rabat",
                    "submission_deadline": "30 déc. 2026",
                    "payment_terms_days": 90,
                },
                "decision": {
                    "verdict": "GO_WITH_CONDITIONS",
                    "priority_tier": "P2",
                    "confidence": "MEDIUM",
                    "one_sentence_recommendation": "Bon potentiel si les devis réseau confirment la marge.",
                    "critical_blockers": [{"title": "Qualification réseau manquante"}],
                    "conditions_to_go": ["Confirmer attestation CNSS valide"],
                },
                "executive_summary": {
                    "next_three_actions": ["Demander 2 devis distributeurs", "Vérifier validité CNSS", "Préparer mémoire technique"],
                },
                "commercial_analysis": {
                    "expected_value": 6500.0,
                    "recommended_price": {"selling_price_ht": 180000.0, "selling_price_ttc": 216000.0, "full_cost_ht": 135000.0, "margin_pct": 25.0},
                },
                "competition": {"competition_level": "MOYENNE", "historical_bidder_count": 5},
                "risk_register": [{"severity": "HIGH", "title": "Délai d'installation court"}],
                "documentation": {
                    "submission_documents": [
                        {"document_name": "Acte d'engagement", "evidence_status": "NOT_PROVIDED"},
                        {"document_name": "Déclaration sur l'honneur", "evidence_status": "PROVIDED_AND_VALID"},
                    ],
                    "conditional_eligibility_documents": [
                        {"document_name": "Attestation fiscale", "evidence_status": "NOT_PROVIDED"},
                    ],
                },
                "sourcing": {"critical_quotes": [{"description": "Switch PoE 48 ports"}]},
                "delivery_execution": {"working_days_remaining": 6.5},
            },
        )
        session.add(run1)
        await session.commit()

        # First call seeds brief with 0 LLM tokens/cost
        m1 = await ensure_analysis_opening_message(session, thread=thread, tenant_id=tenant.id)
        await session.commit()
        assert m1 is not None
        assert m1.cost_usd == 0.0
        assert m1.input_tokens == 0
        assert "Mixte (Produits / Fournitures + Services / Prestations)" in m1.content
        assert "GO sous conditions" in m1.content
        assert "Blocage dur" in m1.content
        assert "Acte d'engagement" in m1.content
        assert "Switch PoE 48 ports" in m1.content
        assert "/ao/660011/analyse" in m1.content
        assert "ne constitue pas un avis juridique" in m1.content

        # Second call is 100% idempotent
        m2 = await ensure_analysis_opening_message(session, thread=thread, tenant_id=tenant.id)
        assert m2.id == m1.id
        all_msgs = (await session.execute(select(AgentMessage).where(AgentMessage.thread_id == thread.id))).scalars().all()
        assert len(all_msgs) == 1
        cits = (await session.execute(select(AgentCitation).where(AgentCitation.message_id == m1.id))).scalars().all()
        assert len(cits) == 1

        # Newer analysis run seeds a fresh opening brief cleanly
        run2 = AiAnalysisRun(
            tenant_id=tenant.id,
            portal_id=660011,
            source_type="ao",
            model="gemini-3.5-flash-lite",
            status="ok",
            schema_version="3.0",
            created_at=t0 + timedelta(hours=1),
            result_json={
                "decision": {"verdict": "GO", "one_sentence_recommendation": "Tous les blocages levés."},
                "opportunity": {"title": tender.title, "reference": "22/2026/CHU"},
            },
        )
        session.add(run2)
        await session.commit()

        m3 = await ensure_analysis_opening_message(session, thread=thread, tenant_id=tenant.id)
        await session.commit()
        assert m3.id != m1.id
        assert "GO — Participer" in m3.content
    finally:
        engine.dispose()


def test_thread_route_and_ui_auto_load_opening_brief():
    chat_py = Path("src/api/routes/agent_chat.py").read_text(encoding="utf-8")
    assert "ensure_analysis_opening_message" in chat_py
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert 'currentAnalysisCta.status === "ready"' in js
    assert "await loadThreadHistory(tid);" in js
