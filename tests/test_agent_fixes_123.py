"""Offline tests for Fixes #1, #2, #3: multi-step tool loop, Radar & Validator tools,
daily USD budget guard, history/context API endpoints, and live JS history/sync."""

from datetime import datetime, timezone
from pathlib import Path
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.api.main import app
from src.engine.agent.budget import check_agent_daily_budget
from src.engine.agent.orchestrator import run_agent_turn
from src.engine.agent.tools import get_tool_subset
from src.models import (
    AgentMessage,
    AgentThread,
    Award,
    Base,
    Buyer,
    DBUser,
    OfferEvidenceDocument,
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


@pytest.mark.asyncio
async def test_multistep_tool_loop_executes_validator_and_accumulates_tokens():
    engine, session = _make_session()
    try:
        tenant = Tenant(id=uuid.UUID("bbbbbbbb-1111-2222-3333-cccccccccccc"), slug="t-val", company_name="Val Co")
        user = DBUser(
            id=uuid.uuid4(),
            email="a@val.ma",
            username="a_val",
            password_hash="h",
            full_name="Amina",
            role="analyst",
            tenant_id=tenant.id,
        )
        buyer = Buyer(id=uuid.uuid4(), slug="chu-test", official_name="CHU Test")
        tender = Tender(
            portal_id=880022,
            source_type="ao",
            reference="05/2026/CHU",
            compound_natural_key="chu:052026:2026",
            buyer_id=buyer.id,
            title="Matériel Médical",
            main_category="Fournitures",
            published_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
            deadline_at=datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
            status="active",
        )
        ev = OfferEvidenceDocument(
            tenant_id=tenant.id,
            portal_id=880022,
            document_id="DOC-SUB-ACTE",
            document_name="Acte d'engagement",
            category="submission",
            evidence_status="PROVIDED_BUT_EXPIRED",
        )
        session.add_all([tenant, user, buyer, tender, ev])
        await session.flush()

        thread = AgentThread(tenant_id=tenant.id, user_id=user.id, portal_id=880022)
        session.add(thread)
        await session.commit()

        assert "run_validator_review" in get_tool_subset("validator")
        assert "get_radar_kpis" in get_tool_subset("radar_qa")

        step_counter = {"n": 0}

        async def _cls(_s, _p):
            return {"scope": "in", "intent": "validator", "language": "fr", "script": "latin", "confidence": 0.99}

        async def _llm(**kwargs):
            step_counter["n"] += 1
            if step_counter["n"] == 1:
                return {
                    "text": "",
                    "tool_calls": [
                        {"name": "run_validator_review", "args": {"portal_id": 880022}},
                        {"name": "disallowed_tool", "args": {}},
                    ],
                    "model": "gemini-3.5-flash-lite",
                    "input_tokens": 200,
                    "output_tokens": 20,
                }
            # Second step receives tool results
            assert kwargs["tool_results"] is not None
            assert any(r["tool"] == "run_validator_review" for r in kwargs["tool_results"])
            assert any(r.get("error") == "tool_not_allowed_for_intent" for r in kwargs["tool_results"])
            return {
                "text": "Point bloquant détecté : Acte d'engagement expiré (indicatif).",
                "tool_calls": [],
                "model": "gemini-3.5-flash-lite",
                "input_tokens": 350,
                "output_tokens": 40,
            }

        res = await run_agent_turn(
            session,
            thread=thread,
            user=user,
            tenant_id=tenant.id,
            user_message="Vérifie mon dossier",
            classifier_fn=_cls,
            llm_fn=_llm,
        )
        assert step_counter["n"] == 2
        assert "run_validator_review" in res["tools_executed"]
        assert res["assistant_message"]["input_tokens"] == 550
        assert res["assistant_message"]["output_tokens"] == 60
        assert any(c["source_ref"] == "validator:880022" for c in res["citations"])
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_daily_budget_guard_soft_and_hard_caps():
    engine, session = _make_session()
    try:
        tenant = Tenant(id=uuid.UUID("cccccccc-1111-2222-3333-dddddddddddd"), slug="t-bud", company_name="Bud Co")
        user = DBUser(id=uuid.uuid4(), email="b@bud.ma", username="b_bud", password_hash="h", full_name="B", role="analyst", tenant_id=tenant.id)
        session.add_all([tenant, user])
        await session.flush()
        thread = AgentThread(tenant_id=tenant.id, user_id=user.id)
        session.add(thread)
        await session.flush()

        # 85% used -> allowed=True, level="soft_warn"
        session.add(AgentMessage(thread_id=thread.id, tenant_id=tenant.id, role="assistant", content="x", cost_usd=0.85))
        await session.commit()
        soft = await check_agent_daily_budget(session, tenant_id=tenant.id, daily_usd_cap=1.0)
        assert soft["allowed"] is True
        assert soft["level"] == "soft_warn"

        # 105% used -> blocked for regular tenant, allowed for platform admin
        session.add(AgentMessage(thread_id=thread.id, tenant_id=tenant.id, role="assistant", content="y", cost_usd=0.20))
        await session.commit()
        hard = await check_agent_daily_budget(session, tenant_id=tenant.id, daily_usd_cap=1.0)
        assert hard["allowed"] is False
        assert hard["level"] == "hard_cap"

        admin_ok = await check_agent_daily_budget(session, tenant_id=tenant.id, daily_usd_cap=1.0, is_platform_admin=True)
        assert admin_ok["allowed"] is True
    finally:
        engine.dispose()


def test_new_routes_mounted_and_js_history_sync_present():
    paths = set(app.openapi()["paths"].keys())
    assert "/api/agent/context" in paths
    assert "/api/agent/threads/{thread_id}/messages" in paths

    js = Path("src/api/static/js/components/agent_chat.js").read_text(encoding="utf-8")
    assert "loadAgentContext" in js
    assert "loadThreadHistory" in js
    assert "bergag-msg-body" in js
    assert "credentials: \"same-origin\"" in js
