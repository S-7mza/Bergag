"""Tests for Moustashar AI <-> Analysis Engine bridge (digest preload + background launch shortlink)."""

from datetime import datetime, timezone
from pathlib import Path
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.engine.agent.analysis_bridge import (
    build_analysis_urls,
    load_latest_analysis_digest,
)
from src.engine.agent.orchestrator import run_agent_turn
from src.models import (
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


def test_build_analysis_urls():
    ao = build_analysis_urls(12345, "ao")
    assert ao["results_url"] == "/ao/12345/analyse"
    assert ao["autorun_url"] == "/ao/12345/analyse?autorun=1"
    assert ao["run_endpoint"] == "/api/tenders/12345/ai-auto/run"

    bdc = build_analysis_urls(67890, "bdc")
    assert bdc["results_url"] == "/avis/67890/analyse"
    assert bdc["autorun_url"] == "/avis/67890/analyse?autorun=1"


@pytest.mark.asyncio
async def test_agent_preloads_analysis_status_missing_then_digest_when_ready():
    engine, session = _make_session()
    try:
        tenant = Tenant(id=uuid.UUID("dddddddd-1111-2222-3333-eeeeeeeeeeee"), slug="t-br", company_name="Bridge Co")
        user = DBUser(
            id=uuid.uuid4(),
            email="br@bridge.ma",
            username="br_user",
            password_hash="h",
            full_name="Nadia",
            role="analyst",
            tenant_id=tenant.id,
        )
        buyer = Buyer(id=uuid.uuid4(), slug="min-br", official_name="Ministère Bridge")
        tender = Tender(
            portal_id=770011,
            source_type="ao",
            reference="057/2026",
            compound_natural_key="min-br:0572026:2026",
            buyer_id=buyer.id,
            title="Fourniture Serveurs",
            main_category="Fournitures",
            published_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            deadline_at=datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
            status="active",
        )
        session.add_all([tenant, user, buyer, tender])
        await session.flush()

        thread = AgentThread(tenant_id=tenant.id, user_id=user.id, portal_id=770011)
        session.add(thread)
        await session.commit()

        # 1. No analysis yet -> status="missing" + shortlink injected into prompt
        captured = []

        async def _cls(_s, _p):
            return {"scope": "in", "intent": "offer_qa", "language": "darija", "script": "latin", "confidence": 0.99}

        async def _llm(**kwargs):
            captured.append(kwargs["system_prompt"])
            return {"text": "Had l'offre mazal ma t7ellletch.", "model": "gemini-3.5-flash-lite", "input_tokens": 100, "output_tokens": 20}

        res_missing = await run_agent_turn(
            session,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="Chno ban lik f had l'offre?",
            classifier_fn=_cls,
            llm_fn=_llm,
        )
        assert res_missing["analysis_cta"]["status"] == "missing"
        assert res_missing["analysis_cta"]["autorun_url"] == "/ao/770011/analyse?autorun=1"
        assert "ANALYSIS_STATUS: NOT_RUN_YET" in captured[0]

        # 2. Save a v3 analysis run -> digest auto-injected on next turn!
        run_row = AiAnalysisRun(
            tenant_id=tenant.id,
            portal_id=770011,
            source_type="ao",
            model="gemini-3.5-flash-lite",
            status="ok",
            schema_version="3.0",
            result_json={
                "meta": {"data_completeness": "HIGH"},
                "decision": {
                    "verdict": "GO_WITH_CONDITIONS",
                    "priority_tier": "P2",
                    "confidence": "HIGH",
                    "submission_readiness": "READY_WITH_CONDITIONS",
                    "one_sentence_recommendation": "Opportunité rentable sous réserve de devis fournisseur.",
                    "critical_blockers": [],
                    "conditions_to_go": ["Obtenir 2 devis fournisseurs"],
                },
                "commercial_analysis": {
                    "expected_value": 4200.0,
                    "win_probability": 0.25,
                    "recommended_price": {"selling_price_ht": 120000.0, "selling_price_ttc": 144000.0, "full_cost_ht": 90000.0, "margin_pct": 25.0},
                },
                "competition": {"competition_level": "MOYENNE", "historical_bidder_count": 4},
                "documentation": {"submission_documents": [{"evidence_status": "NOT_PROVIDED"}]},
            },
        )
        session.add(run_row)
        await session.commit()

        cta, digest = await load_latest_analysis_digest(session, tenant_id=tenant.id, portal_id=770011)
        assert cta["status"] == "ready"
        assert cta["verdict"] == "GO_WITH_CONDITIONS"
        assert digest["missing_submission_docs"] == 1

        res_ready = await run_agent_turn(
            session,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="Wach nparticipe f had l'offre?",
            classifier_fn=_cls,
            llm_fn=_llm,
        )
        assert res_ready["analysis_cta"]["status"] == "ready"
        assert "ANALYSIS_RESULTS_DIGEST:" in captured[1]
        assert "GO_WITH_CONDITIONS" in captured[1]
        assert "120000.0" in captured[1]
        assert any(c["source_ref"] == "v3:770011:digest" for c in res_ready["citations"])
    finally:
        engine.dispose()


def test_ui_shortlink_keepalive_and_watching_mode():
    drawer = Path("src/api/templates/partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    oa_js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")

    assert "bergag-agent-analysis-bar" in drawer
    assert "bergag-agent-analysis-btn" in drawer
    assert "launchAnalysisAndOpen" in js
    assert "keepalive: true" in js
    assert 'ev === "analysis_cta"' in js
    assert "data.active_profile_slug" in js
    assert "l.lot_num" in js
    assert "autorun" in oa_js
    assert "watching" in oa_js
    assert "pollForAnalysisResult" in oa_js
