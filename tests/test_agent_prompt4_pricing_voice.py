"""Tests for Prompt 4: voice pricing, spoken French amounts, Decimal what-if, Art. 91 ceiling & RFQ."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest

from src.engine.agent.actions import build_spoken_summary, create_proposal, reject_action
from src.engine.agent.live_voice import LIVE_VOICE_ALLOWED_TOOLS
from src.engine.agent.pricing_voice import (
    build_pricing_impact_summary,
    build_supplier_price_proposal,
    check_art91_ceiling,
    compute_quote_totals,
    create_supplier_rfq_draft,
    match_supplier_quote_lines,
    parse_spoken_amount,
    price_whatif,
)
from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY
from src.models.agent import AgentThread
from tests.test_agent_runtime_api import _make_session

TEST_TENANT_ID = uuid.UUID("11111111-2222-3333-4444-5555555555cc")


def _run(coro):
    return asyncio.run(coro)


def test_dictated_french_and_numeric_create_same_proposal():
    items = [
        {"line_no": 1, "quantity": 10, "unit_cost_ht": 500},
        {"line_no": 3, "quantity": 4, "unit_cost_ht": 900},
    ]
    assert parse_spoken_amount("mille deux cent cinquante") == Decimal("1250.00")
    assert parse_spoken_amount("1250") == Decimal("1250.00")
    assert parse_spoken_amount("1 250,00 DH HT") == Decimal("1250.00")

    p_words = build_supplier_price_proposal(
        portal_id=433843, line_no=3, supplier="Atlas", unit_price_ht="mille deux cent cinquante",
        current_items=items, margin_pct=20, logistics_ht=0, tva_rate=20,
    )
    p_digits = build_supplier_price_proposal(
        portal_id=433843, line_no=3, supplier="Atlas", unit_price_ht="1250",
        current_items=items, margin_pct=20, logistics_ht=0, tva_rate=20,
    )
    assert p_words["unit_price_ht_decimal"] == p_digits["unit_price_ht_decimal"] == "1250.00"
    assert p_words["payload"] == p_digits["payload"]
    assert p_words["spoken_summary"] == p_digits["spoken_summary"]
    assert p_words["source"] == "voice"
    assert p_words["risk_tier"] == 2
    assert "ligne 3 passe de 900 à 1 250 DH HT" in p_words["spoken_summary"]


def test_hand_computed_totals_match_to_the_centime():
    # Matches Bergag real case: cost=18000 + log=2400 = 20400, margin=25% -> gross=5100, sell_ht=25500, tva=5100, sell_ttc=30600
    items = [{"line_no": 1, "quantity": 1, "unit_cost_ht": "18000.00"}]
    totals = compute_quote_totals(items, margin_pct="25", logistics_ht="2400.00", tva_rate="20")
    assert totals["cost_total_ht"] == Decimal("20400.00")
    assert totals["gross_margin_mad"] == Decimal("5100.00")
    assert totals["sell_ht"] == Decimal("25500.00")
    assert totals["tva_mad"] == Decimal("5100.00")
    assert totals["sell_ttc"] == Decimal("30600.00")

    # Fractional centime precision test
    items2 = [{"line_no": 1, "quantity": 3, "unit_cost_ht": "33.33"}]
    t2 = compute_quote_totals(items2, margin_pct="15.5", logistics_ht="10.01", tva_rate="20")
    assert t2["subtotal_cost_ht"] == Decimal("99.99")
    assert t2["cost_total_ht"] == Decimal("110.00")
    assert t2["gross_margin_mad"] == Decimal("17.05")
    assert t2["sell_ht"] == Decimal("127.05")
    assert t2["tva_mad"] == Decimal("25.41")
    assert t2["sell_ttc"] == Decimal("152.46")


def test_spoken_summary_impact_template_matches_spec():
    msg = build_pricing_impact_summary(
        line_changes=[{"line_no": 3, "before": 900, "after": 1250}],
        margin_before=22,
        margin_after=17,
        total_ht_after=48300,
    )
    assert msg == "ligne 3 passe de 900 à 1 250 DH HT, la marge passe de 22 à 17 %, total 48 300 DH HT."

    via_actions = build_spoken_summary(
        "update_pricing",
        {
            "lines": {"3": {"before": 900, "after": 1250}},
            "margin_before_pct": 22,
            "margin_after_pct": 17,
            "total_ht_after": 48300,
        },
        lang="fr",
    )
    assert via_actions == msg


def test_proposal_discarded_on_reject():
    _, session = _make_session()
    thread = AgentThread(id=uuid.uuid4(), tenant_id=TEST_TENANT_ID, user_id=uuid.uuid4(), title="Pricing")
    session.add(thread)

    async def _go():
        act = await create_proposal(
            session,
            tenant_id=TEST_TENANT_ID,
            thread_id=thread.id,
            user_id=None,
            kind="update_pricing",
            risk_tier=2,
            payload={"portal_id": 433843, "line_costs_ht": {"3": 1250}},
            diff={
                "lines": {"3": {"before": 900, "after": 1250}},
                "margin_before_pct": 22,
                "margin_after_pct": 17,
                "total_ht_after": 48300,
            },
        )
        assert act.status == "proposed"
        assert "1 250 DH HT" in act.spoken_summary
        rejected = await reject_action(session, tenant_id=TEST_TENANT_ID, action_id=act.id)
        assert rejected.get("status") == "rejected" or rejected.get("action", {}).get("status") == "rejected"

    _run(_go())


def test_price_whatif_read_only_free_with_corridor_scenarios():
    items = [{"line_no": 1, "quantity": 10, "unit_cost_ht": 100}]
    snapshot_before = [dict(i) for i in items]
    res = price_whatif(
        items,
        current_margin_pct=20,
        current_logistics_ht=0,
        current_tva_rate=20,
        new_margin_pct=30,
        price_corridor={
            "sample_size": 12,
            "tax_basis": "TTC",
            "confidence": "Haute",
            "p25_mad": 1200,
            "median_mad": 1500,
            "p75_mad": 1800,
        },
    )
    assert items == snapshot_before
    assert res["read_only"] is True
    assert res["credits_charged"] == 0
    assert res["current"]["sell_ht"] == 1200.0
    assert res["simulated"]["sell_ht"] == 1300.0
    assert res["delta"]["sell_ht"] == 100.0
    assert res["scenarios"]["aggressive"] == 1200
    assert res["scenarios"]["balanced"] == 1500
    assert res["scenarios"]["safe"] == 1800
    assert res["scenarios"]["tax_basis"] == "TTC"
    assert res["scenarios"]["sample_size"] == 12
    assert "n=12" in res["spoken_summary"]
    assert "TTC" in res["spoken_summary"]


@pytest.mark.parametrize(
    "consumed,offer,expected_exceeded,expected_phrase",
    [
        (100000, 50000, False, "il reste 350 000 DH TTC"),
        (480000, 20000, False, "il reste 0 DH TTC"),
        (450000, 80000, True, "tu dépasses le plafond Article 91 de 30 000 DH TTC"),
    ],
)
def test_check_ceiling_matches_eligibility_on_three_fixtures(consumed, offer, expected_exceeded, expected_phrase):
    res = check_art91_ceiling(portal_id=433843, offer_total_ttc=offer, consumed_ttc=consumed, ceiling_ttc=500000)
    assert res["credits_charged"] == 0
    assert res["exceeded"] is expected_exceeded
    assert expected_phrase in res["spoken_summary"]


def test_ingest_supplier_quote_matching_and_unmatched_confirmation():
    bordereau = [
        {"line_no": 1, "designation": "Sacs poubelle parfumés 60 litres"},
        {"line_no": 2, "designation": "Eau de Javel concentrée bidon 5L"},
    ]
    extracted = [
        {"designation": "Sacs poubelle 60 litres pack", "unit_price_ht": "45"},
        {"designation": "Gants jetables nitrile boîte", "unit_price_ht": "90"},
    ]
    res = match_supplier_quote_lines(extracted, bordereau)
    assert len(res["proposed_lines"]) == 1
    assert res["proposed_lines"][0]["line_no"] == 1
    assert res["proposed_lines"][0]["unit_price_ht"] == 45.0
    assert len(res["unmatched_to_confirm"]) == 1
    assert res["unmatched_to_confirm"][0]["status"] == "à confirmer"
    assert res["estimated_credits"] == 2


def test_create_supplier_rfq_export_only_without_mailer():
    res = create_supplier_rfq_draft(
        portal_id=433843,
        lines=[{"line_no": 1, "designation": "Sacs poubelle 60L", "quantity": 100}],
        supplier_name="Atlas Distribution",
        company={"raison_social": "BERGAG TEST SARL"},
        mailer_available=False,
    )
    assert res["ok"] is True
    assert res["file_name"] == "rfq_fournisseur_433843.docx"
    assert res["bytes_size"] > 1000
    assert res["sent"] is False
    assert res["send_status"] == "export_only_no_mailer"
    assert "Aucun serveur mail" in res["spoken_summary"]


def test_prompt4_tools_and_subsets_integrity():
    for intent, tools in INTENT_TOOL_SUBSETS.items():
        assert len(tools) <= 5, f"{intent} exceeds 5 tools"
    for name in ("record_supplier_price", "ingest_supplier_quote", "price_whatif", "check_ceiling", "create_supplier_rfq"):
        assert name in TOOL_REGISTRY
        assert name in LIVE_VOICE_ALLOWED_TOOLS
